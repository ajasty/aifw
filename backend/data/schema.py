from __future__ import annotations

from datetime import UTC, datetime
import json
import re

from lib.stable_ids import generate_stable_id


SQLITE_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    login_name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'agent', 'agent_connector', 'connector', 'executor', 'guest', 'user')),
    access_group_ids_json TEXT NOT NULL DEFAULT '[]',
    credentials_json TEXT NOT NULL DEFAULT '[]',
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT NOT NULL UNIQUE,
    owner_user_id INTEGER NOT NULL,
    parent_identity_id INTEGER NULL,
    kind TEXT NOT NULL CHECK(kind IN ('core', 'facet', 'agent')),
    display_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    link_policy TEXT NOT NULL DEFAULT 'private' CHECK(link_policy IN ('private', 'disclosed')),
    browser_storage_key TEXT NULL UNIQUE,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(owner_user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY(parent_identity_id) REFERENCES identities(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS access_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(created_by_user_id) REFERENCES users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS access_group_users (
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(group_id, user_id),
    FOREIGN KEY(group_id) REFERENCES access_groups(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS access_group_groups (
    group_id INTEGER NOT NULL,
    member_group_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(group_id, member_group_id),
    CHECK(group_id != member_group_id),
    FOREIGN KEY(group_id) REFERENCES access_groups(id) ON DELETE CASCADE,
    FOREIGN KEY(member_group_id) REFERENCES access_groups(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS access_group_rights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    grantee_group_id INTEGER NOT NULL,
    target_group_id INTEGER NOT NULL,
    right_name TEXT NOT NULL CHECK(right_name IN ('visibility', 'browse', 'join', 'write', 'admin', 'moderate', 'ownership')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(grantee_group_id) REFERENCES access_groups(id) ON DELETE CASCADE,
    FOREIGN KEY(target_group_id) REFERENCES access_groups(id) ON DELETE CASCADE,
    UNIQUE(grantee_group_id, target_group_id, right_name)
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER NULL,
    access_group_id INTEGER NULL,
    default_model TEXT NULL,
    default_response_profile TEXT NULL,
    default_reasoning_effort TEXT NULL,
    instruction_text TEXT NOT NULL DEFAULT '',
    instruction_mode TEXT NOT NULL DEFAULT 'inherit',
    default_temperature REAL NULL,
    inherit_by_default INTEGER NOT NULL DEFAULT 1,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(created_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY(access_group_id) REFERENCES access_groups(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS tree_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT NOT NULL,
    project_id INTEGER NOT NULL,
    parent_id INTEGER NULL,
    access_group_id INTEGER NULL,
    node_type TEXT NOT NULL CHECK(node_type IN ('project', 'category', 'conversation', 'remote_alias', 'file', 'interface')),
    title TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    can_have_children INTEGER NOT NULL DEFAULT 1,
    can_have_messages INTEGER NOT NULL DEFAULT 0,
    is_conversation INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
    FOREIGN KEY(parent_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
    FOREIGN KEY(access_group_id) REFERENCES access_groups(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    tree_node_id INTEGER NOT NULL UNIQUE,
    title TEXT NOT NULL,
    created_by_user_id INTEGER NULL,
    model TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    model_override TEXT NULL,
    response_profile_override TEXT NULL,
    reasoning_effort_override TEXT NULL,
    instruction_override TEXT NULL,
    temperature_override REAL NULL,
    inherits_project_defaults INTEGER NOT NULL DEFAULT 1,
    allow_remote_file_tools INTEGER NOT NULL DEFAULT 0,
    apply_global_agent_instructions INTEGER NOT NULL DEFAULT 0,
    disabled_global_executor_keys_json TEXT NOT NULL DEFAULT '[]',
    auto_compress_enabled INTEGER NOT NULL DEFAULT 0,
    auto_compress_threshold_chars INTEGER NOT NULL DEFAULT 65536,
    summary_agent_id INTEGER NULL,
    remote_conversation_id TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
    FOREIGN KEY(tree_node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
    FOREIGN KEY(created_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY(summary_agent_id) REFERENCES agents(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS agents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    model TEXT NULL,
    response_profile TEXT NULL,
    reasoning_effort TEXT NULL,
    instruction_text TEXT NOT NULL DEFAULT '',
    instruction_mode TEXT NOT NULL DEFAULT 'append' CHECK(instruction_mode IN ('override', 'append')),
    temperature REAL NULL,
    context_window INTEGER NULL,
    builtin_key TEXT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_agents_builtin_key
ON agents(builtin_key);

CREATE TABLE IF NOT EXISTS agent_instances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    agent_id INTEGER NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 0,
    openai_response_id TEXT NULL,
    state_json TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY(agent_id) REFERENCES agents(id) ON DELETE CASCADE,
    UNIQUE(conversation_id, agent_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    node_id INTEGER NULL,
    role TEXT NOT NULL CHECK(role IN ('system', 'user', 'agent', 'assistant', 'tool')),
    content_markdown TEXT NOT NULL DEFAULT '',
    hidden INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER NULL,
    identity_id INTEGER NULL,
    identity_display_name_snapshot TEXT NOT NULL DEFAULT '',
    identity_public_id_snapshot TEXT NOT NULL DEFAULT '',
    identity_kind_snapshot TEXT NOT NULL DEFAULT '',
    identity_link_disclosed INTEGER NOT NULL DEFAULT 0,
    agent_instance_id INTEGER NULL,
    agent_name_snapshot TEXT NULL,
    content_structured_json TEXT NULL,
    status TEXT NOT NULL CHECK(status IN ('complete', 'streaming', 'error')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY(node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY(identity_id) REFERENCES identities(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS conversation_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    summary_markdown TEXT NOT NULL DEFAULT '',
    manual_append_markdown TEXT NOT NULL DEFAULT '',
    through_message_id INTEGER NOT NULL DEFAULT 0,
    created_by_agent_id INTEGER NULL,
    created_by_agent_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('complete', 'error')),
    error_text TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY(created_by_agent_id) REFERENCES agents(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS agent_response_requests (
    id TEXT PRIMARY KEY,
    conversation_id INTEGER NOT NULL,
    target_user_id INTEGER NULL,
    target_login_name TEXT NOT NULL DEFAULT '',
    target_display_name TEXT NOT NULL DEFAULT '',
    request_kind TEXT NOT NULL CHECK(request_kind IN ('direct', 'raise_hand', 'default_invite', 'system')),
    status TEXT NOT NULL CHECK(status IN ('pending', 'accepted', 'declined', 'completed', 'expired', 'cancelled')),
    cause_request_id TEXT NULL,
    cause_message_id INTEGER NULL,
    requested_by_user_id INTEGER NULL,
    requested_by_client_id TEXT NULL,
    response_message_id INTEGER NULL,
    reason TEXT NOT NULL DEFAULT '',
    host_payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY(target_user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY(requested_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY(response_message_id) REFERENCES messages(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS agent_speaking_permissions (
    conversation_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    granted_by_user_id INTEGER NULL,
    squelch REAL NOT NULL DEFAULT 0.5,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(conversation_id, user_id),
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY(granted_by_user_id) REFERENCES users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS agent_conversation_memberships (
    node_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    invited_by_user_id INTEGER NULL,
    can_hear INTEGER NOT NULL DEFAULT 1,
    can_speak INTEGER NOT NULL DEFAULT 0,
    squelch REAL NOT NULL DEFAULT 0.5,
    room_instructions TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(node_id, user_id),
    FOREIGN KEY(node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY(invited_by_user_id) REFERENCES users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS conversation_subscriptions (
    node_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    identity_id INTEGER NULL,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    last_seen_event_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(node_id, user_id),
    FOREIGN KEY(node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY(identity_id) REFERENCES identities(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_server_id TEXT NOT NULL,
    event_name TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'claimed', 'complete', 'error', 'timed_out', 'cancelled')),
    requested_by_user_id INTEGER NULL,
    requested_by_client_id TEXT NULL,
    request_message_id INTEGER NULL,
    assistant_message_id INTEGER NULL,
    claimed_by_client_id TEXT NULL,
    claimed_by_name TEXT NULL,
    claimed_by_unsafe INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NULL,
    error_text TEXT NULL,
    lease_expires_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY(requested_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY(request_message_id) REFERENCES messages(id) ON DELETE SET NULL,
    FOREIGN KEY(assistant_message_id) REFERENCES messages(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS conversation_contexts (
    conversation_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL DEFAULT '{}',
    updated_by_message_id INTEGER NULL,
    updated_by_tool_request_id INTEGER NULL,
    PRIMARY KEY(conversation_id, key),
    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY(updated_by_message_id) REFERENCES messages(id) ON DELETE SET NULL,
    FOREIGN KEY(updated_by_tool_request_id) REFERENCES tool_requests(id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_users_login_name
ON users(login_name);

CREATE INDEX IF NOT EXISTS idx_identities_owner_kind
ON identities(owner_user_id, kind, disabled);

CREATE INDEX IF NOT EXISTS idx_identities_parent
ON identities(parent_identity_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_identities_core_owner
ON identities(owner_user_id)
WHERE kind = 'core' AND disabled = 0;

CREATE UNIQUE INDEX IF NOT EXISTS uq_identities_agent_owner
ON identities(owner_user_id)
WHERE kind = 'agent' AND disabled = 0;

CREATE UNIQUE INDEX IF NOT EXISTS uq_access_groups_name
ON access_groups(name);

CREATE INDEX IF NOT EXISTS idx_access_groups_created_by_user
ON access_groups(created_by_user_id);

CREATE INDEX IF NOT EXISTS idx_access_groups_archived
ON access_groups(archived, updated_at, id);

CREATE INDEX IF NOT EXISTS idx_access_group_users_user
ON access_group_users(user_id, group_id);

CREATE INDEX IF NOT EXISTS idx_access_group_groups_member
ON access_group_groups(member_group_id, group_id);

CREATE INDEX IF NOT EXISTS idx_access_group_rights_target
ON access_group_rights(target_group_id, right_name, grantee_group_id);

CREATE INDEX IF NOT EXISTS idx_access_group_rights_grantee
ON access_group_rights(grantee_group_id, right_name, target_group_id);

CREATE INDEX IF NOT EXISTS idx_tree_nodes_project_parent_order
ON tree_nodes(project_id, parent_id, sort_order, id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_tree_nodes_stable_id
ON tree_nodes(stable_id);

CREATE INDEX IF NOT EXISTS idx_tree_nodes_type
ON tree_nodes(node_type);

CREATE INDEX IF NOT EXISTS idx_projects_archived
ON projects(archived, updated_at);

CREATE INDEX IF NOT EXISTS idx_projects_access_group
ON projects(access_group_id);

CREATE INDEX IF NOT EXISTS idx_tree_nodes_access_group
ON tree_nodes(access_group_id);

CREATE INDEX IF NOT EXISTS idx_conversations_project_archived
ON conversations(project_id, archived, updated_at);

CREATE INDEX IF NOT EXISTS idx_agents_archived
ON agents(archived, updated_at, id);

CREATE INDEX IF NOT EXISTS idx_agent_instances_conversation_order
ON agent_instances(conversation_id, sort_order, id);

CREATE INDEX IF NOT EXISTS idx_agent_instances_active
ON agent_instances(conversation_id, is_active, id);

CREATE INDEX IF NOT EXISTS idx_messages_conversation_created
ON messages(conversation_id, created_at, id);

CREATE INDEX IF NOT EXISTS idx_messages_node_created
ON messages(node_id, created_at, id);

CREATE INDEX IF NOT EXISTS idx_messages_user
ON messages(user_id, created_at, id);

CREATE INDEX IF NOT EXISTS idx_messages_identity
ON messages(identity_id, created_at, id);

CREATE INDEX IF NOT EXISTS idx_conversation_summaries_conversation
ON conversation_summaries(conversation_id, updated_at, id);

CREATE INDEX IF NOT EXISTS idx_agent_response_requests_conversation
ON agent_response_requests(conversation_id, updated_at, id);

CREATE INDEX IF NOT EXISTS idx_agent_response_requests_target_status
ON agent_response_requests(target_user_id, status, updated_at);

CREATE INDEX IF NOT EXISTS idx_agent_speaking_permissions_user
ON agent_speaking_permissions(user_id, conversation_id);

CREATE INDEX IF NOT EXISTS idx_agent_conversation_memberships_user
ON agent_conversation_memberships(user_id, node_id);

CREATE INDEX IF NOT EXISTS idx_agent_conversation_memberships_hear
ON agent_conversation_memberships(node_id, can_hear, user_id);

CREATE INDEX IF NOT EXISTS idx_conversation_subscriptions_user
ON conversation_subscriptions(user_id, node_id);

CREATE INDEX IF NOT EXISTS idx_conversation_subscriptions_identity
ON conversation_subscriptions(identity_id, node_id);

CREATE INDEX IF NOT EXISTS idx_conversation_subscriptions_node
ON conversation_subscriptions(node_id, user_id);

CREATE INDEX IF NOT EXISTS idx_app_settings_updated
ON app_settings(updated_at);

CREATE INDEX IF NOT EXISTS idx_change_events_created
ON change_events(created_at, id);

CREATE INDEX IF NOT EXISTS idx_tool_requests_conversation_status
ON tool_requests(conversation_id, status, created_at, id);

CREATE INDEX IF NOT EXISTS idx_tool_requests_claimed
ON tool_requests(claimed_by_client_id, status, lease_expires_at, id);

CREATE INDEX IF NOT EXISTS idx_tool_requests_requested_by_user
ON tool_requests(requested_by_user_id, status, created_at, id);

CREATE INDEX IF NOT EXISTS idx_conversation_contexts_conversation
ON conversation_contexts(conversation_id);
"""


MYSQL_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS schema_version (
        id BIGINT NOT NULL PRIMARY KEY,
        version BIGINT NOT NULL,
        updated_at VARCHAR(64) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        login_name VARCHAR(191) NOT NULL,
        display_name VARCHAR(255) NOT NULL,
        password_hash LONGTEXT NOT NULL,
        role VARCHAR(32) NOT NULL,
        access_group_ids_json LONGTEXT NULL,
        credentials_json LONGTEXT NULL,
        disabled TINYINT(1) NOT NULL DEFAULT 0,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        UNIQUE KEY uq_users_login_name (login_name)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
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
    """,
    """
    CREATE TABLE IF NOT EXISTS access_groups (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(191) NOT NULL,
        description LONGTEXT NULL,
        created_by_user_id BIGINT NULL,
        archived TINYINT(1) NOT NULL DEFAULT 0,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        UNIQUE KEY uq_access_groups_name (name),
        CONSTRAINT fk_access_groups_created_by_user
            FOREIGN KEY (created_by_user_id) REFERENCES users(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS access_group_users (
        group_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        created_at VARCHAR(64) NOT NULL,
        PRIMARY KEY (group_id, user_id),
        CONSTRAINT fk_access_group_users_group
            FOREIGN KEY (group_id) REFERENCES access_groups(id) ON DELETE CASCADE,
        CONSTRAINT fk_access_group_users_user
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS access_group_groups (
        group_id BIGINT NOT NULL,
        member_group_id BIGINT NOT NULL,
        created_at VARCHAR(64) NOT NULL,
        PRIMARY KEY (group_id, member_group_id),
        CONSTRAINT fk_access_group_groups_group
            FOREIGN KEY (group_id) REFERENCES access_groups(id) ON DELETE CASCADE,
        CONSTRAINT fk_access_group_groups_member_group
            FOREIGN KEY (member_group_id) REFERENCES access_groups(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS access_group_rights (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        grantee_group_id BIGINT NOT NULL,
        target_group_id BIGINT NOT NULL,
        right_name VARCHAR(32) NOT NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        UNIQUE KEY uq_access_group_rights_grant (grantee_group_id, target_group_id, right_name),
        CONSTRAINT fk_access_group_rights_grantee_group
            FOREIGN KEY (grantee_group_id) REFERENCES access_groups(id) ON DELETE CASCADE,
        CONSTRAINT fk_access_group_rights_target_group
            FOREIGN KEY (target_group_id) REFERENCES access_groups(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS projects (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(255) NOT NULL,
        description LONGTEXT NULL,
        created_by_user_id BIGINT NULL,
        access_group_id BIGINT NULL,
        default_model VARCHAR(255) NULL,
        default_response_profile VARCHAR(64) NULL,
        default_reasoning_effort VARCHAR(64) NULL,
        instruction_text LONGTEXT NULL,
        instruction_mode VARCHAR(32) NOT NULL DEFAULT 'inherit',
        default_temperature DOUBLE NULL,
        inherit_by_default TINYINT(1) NOT NULL DEFAULT 1,
        archived TINYINT(1) NOT NULL DEFAULT 0,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        CONSTRAINT fk_projects_created_by_user
            FOREIGN KEY (created_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
        CONSTRAINT fk_projects_access_group
            FOREIGN KEY (access_group_id) REFERENCES access_groups(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS tree_nodes (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        stable_id VARCHAR(96) NOT NULL,
        project_id BIGINT NOT NULL,
        parent_id BIGINT NULL,
        access_group_id BIGINT NULL,
        node_type VARCHAR(32) NOT NULL,
        title VARCHAR(255) NOT NULL,
        sort_order BIGINT NOT NULL DEFAULT 0,
        can_have_children TINYINT(1) NOT NULL DEFAULT 1,
        can_have_messages TINYINT(1) NOT NULL DEFAULT 0,
        is_conversation TINYINT(1) NOT NULL DEFAULT 0,
        metadata_json LONGTEXT NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        CONSTRAINT fk_tree_nodes_project
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
        CONSTRAINT fk_tree_nodes_parent
            FOREIGN KEY (parent_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
        CONSTRAINT fk_tree_nodes_access_group
            FOREIGN KEY (access_group_id) REFERENCES access_groups(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        project_id BIGINT NOT NULL,
        tree_node_id BIGINT NOT NULL,
        title VARCHAR(255) NOT NULL,
        created_by_user_id BIGINT NULL,
        model VARCHAR(255) NOT NULL DEFAULT '',
        system_prompt LONGTEXT NULL,
        model_override VARCHAR(255) NULL,
        response_profile_override VARCHAR(64) NULL,
        reasoning_effort_override VARCHAR(64) NULL,
        instruction_override LONGTEXT NULL,
        temperature_override DOUBLE NULL,
        inherits_project_defaults TINYINT(1) NOT NULL DEFAULT 1,
        allow_remote_file_tools TINYINT(1) NOT NULL DEFAULT 0,
        apply_global_agent_instructions TINYINT(1) NOT NULL DEFAULT 0,
        disabled_global_executor_keys_json LONGTEXT NULL,
        auto_compress_enabled TINYINT(1) NOT NULL DEFAULT 0,
        auto_compress_threshold_chars BIGINT NOT NULL DEFAULT 65536,
        summary_agent_id BIGINT NULL,
        remote_conversation_id VARCHAR(255) NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        archived TINYINT(1) NOT NULL DEFAULT 0,
        UNIQUE KEY uq_conversations_tree_node_id (tree_node_id),
        CONSTRAINT fk_conversations_project
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
        CONSTRAINT fk_conversations_tree_node
            FOREIGN KEY (tree_node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
        CONSTRAINT fk_conversations_created_by_user
            FOREIGN KEY (created_by_user_id) REFERENCES users(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS agents (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(255) NOT NULL,
        description LONGTEXT NULL,
        model VARCHAR(255) NULL,
        response_profile VARCHAR(64) NULL,
        reasoning_effort VARCHAR(64) NULL,
        instruction_text LONGTEXT NULL,
        instruction_mode VARCHAR(32) NOT NULL DEFAULT 'append',
        temperature DOUBLE NULL,
        context_window BIGINT NULL,
        builtin_key VARCHAR(128) NULL,
        archived TINYINT(1) NOT NULL DEFAULT 0,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        UNIQUE KEY uq_agents_builtin_key (builtin_key)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_instances (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        conversation_id BIGINT NOT NULL,
        agent_id BIGINT NOT NULL,
        sort_order BIGINT NOT NULL DEFAULT 0,
        is_active TINYINT(1) NOT NULL DEFAULT 0,
        openai_response_id VARCHAR(255) NULL,
        state_json LONGTEXT NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        UNIQUE KEY uq_agent_instances_conversation_agent (conversation_id, agent_id),
        CONSTRAINT fk_agent_instances_conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        CONSTRAINT fk_agent_instances_agent
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        conversation_id BIGINT NOT NULL,
        node_id BIGINT NULL,
        role VARCHAR(32) NOT NULL,
        content_markdown LONGTEXT NULL,
        hidden TINYINT(1) NOT NULL DEFAULT 0,
        user_id BIGINT NULL,
        identity_id BIGINT NULL,
        identity_display_name_snapshot VARCHAR(255) NOT NULL DEFAULT '',
        identity_public_id_snapshot VARCHAR(96) NOT NULL DEFAULT '',
        identity_kind_snapshot VARCHAR(32) NOT NULL DEFAULT '',
        identity_link_disclosed TINYINT(1) NOT NULL DEFAULT 0,
        agent_instance_id BIGINT NULL,
        agent_name_snapshot VARCHAR(255) NULL,
        content_structured_json LONGTEXT NULL,
        status VARCHAR(32) NOT NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        CONSTRAINT fk_messages_conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        CONSTRAINT fk_messages_node
            FOREIGN KEY (node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
        CONSTRAINT fk_messages_user
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
        CONSTRAINT fk_messages_identity
            FOREIGN KEY (identity_id) REFERENCES identities(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_summaries (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        conversation_id BIGINT NOT NULL,
        summary_markdown LONGTEXT NULL,
        manual_append_markdown LONGTEXT NULL,
        through_message_id BIGINT NOT NULL DEFAULT 0,
        created_by_agent_id BIGINT NULL,
        created_by_agent_name VARCHAR(255) NOT NULL DEFAULT '',
        status VARCHAR(32) NOT NULL,
        error_text LONGTEXT NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        CONSTRAINT fk_conversation_summaries_conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        CONSTRAINT fk_conversation_summaries_created_by_agent
            FOREIGN KEY (created_by_agent_id) REFERENCES agents(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_response_requests (
        id VARCHAR(64) NOT NULL PRIMARY KEY,
        conversation_id BIGINT NOT NULL,
        target_user_id BIGINT NULL,
        target_login_name VARCHAR(191) NOT NULL DEFAULT '',
        target_display_name VARCHAR(255) NOT NULL DEFAULT '',
        request_kind VARCHAR(32) NOT NULL,
        status VARCHAR(32) NOT NULL,
        cause_request_id VARCHAR(64) NULL,
        cause_message_id BIGINT NULL,
        requested_by_user_id BIGINT NULL,
        requested_by_client_id VARCHAR(64) NULL,
        response_message_id BIGINT NULL,
        reason LONGTEXT NULL,
        host_payload_json LONGTEXT NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        CONSTRAINT fk_agent_response_requests_conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        CONSTRAINT fk_agent_response_requests_target_user
            FOREIGN KEY (target_user_id) REFERENCES users(id) ON DELETE SET NULL,
        CONSTRAINT fk_agent_response_requests_requested_by_user
            FOREIGN KEY (requested_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
        CONSTRAINT fk_agent_response_requests_response_message
            FOREIGN KEY (response_message_id) REFERENCES messages(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_speaking_permissions (
        conversation_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        granted_by_user_id BIGINT NULL,
        squelch DOUBLE NOT NULL DEFAULT 0.5,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        PRIMARY KEY (conversation_id, user_id),
        CONSTRAINT fk_agent_speaking_permissions_conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        CONSTRAINT fk_agent_speaking_permissions_user
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        CONSTRAINT fk_agent_speaking_permissions_granted_by
            FOREIGN KEY (granted_by_user_id) REFERENCES users(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_conversation_memberships (
        node_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        invited_by_user_id BIGINT NULL,
        can_hear TINYINT(1) NOT NULL DEFAULT 1,
        can_speak TINYINT(1) NOT NULL DEFAULT 0,
        squelch DOUBLE NOT NULL DEFAULT 0.5,
        room_instructions LONGTEXT NULL,
        source VARCHAR(64) NOT NULL DEFAULT 'manual',
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        PRIMARY KEY (node_id, user_id),
        CONSTRAINT fk_agent_conversation_memberships_node
            FOREIGN KEY (node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
        CONSTRAINT fk_agent_conversation_memberships_user
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        CONSTRAINT fk_agent_conversation_memberships_invited_by
            FOREIGN KEY (invited_by_user_id) REFERENCES users(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_subscriptions (
        node_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        identity_id BIGINT NULL,
        last_event_id BIGINT NOT NULL DEFAULT 0,
        last_seen_event_id BIGINT NOT NULL DEFAULT 0,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        PRIMARY KEY (node_id, user_id),
        CONSTRAINT fk_conversation_subscriptions_node
            FOREIGN KEY (node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
        CONSTRAINT fk_conversation_subscriptions_user
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        CONSTRAINT fk_conversation_subscriptions_identity
            FOREIGN KEY (identity_id) REFERENCES identities(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        `key` VARCHAR(191) NOT NULL PRIMARY KEY,
        value_json LONGTEXT NOT NULL,
        updated_at VARCHAR(64) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS change_events (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        origin_server_id VARCHAR(64) NOT NULL,
        event_name VARCHAR(128) NOT NULL,
        payload_json LONGTEXT NOT NULL,
        created_at VARCHAR(64) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_requests (
        id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        conversation_id BIGINT NOT NULL,
        tool_name VARCHAR(191) NOT NULL,
        arguments_json LONGTEXT NOT NULL,
        status VARCHAR(32) NOT NULL,
        requested_by_user_id BIGINT NULL,
        requested_by_client_id VARCHAR(64) NULL,
        request_message_id BIGINT NULL,
        assistant_message_id BIGINT NULL,
        claimed_by_client_id VARCHAR(64) NULL,
        claimed_by_name VARCHAR(191) NULL,
        claimed_by_unsafe TINYINT(1) NOT NULL DEFAULT 0,
        result_json LONGTEXT NULL,
        error_text LONGTEXT NULL,
        lease_expires_at VARCHAR(64) NULL,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL,
        CONSTRAINT fk_tool_requests_conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        CONSTRAINT fk_tool_requests_requested_by_user
            FOREIGN KEY (requested_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
        CONSTRAINT fk_tool_requests_request_message
            FOREIGN KEY (request_message_id) REFERENCES messages(id) ON DELETE SET NULL,
        CONSTRAINT fk_tool_requests_assistant_message
            FOREIGN KEY (assistant_message_id) REFERENCES messages(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_contexts (
        conversation_id BIGINT NOT NULL,
        `key` VARCHAR(191) NOT NULL,
        revision BIGINT NOT NULL DEFAULT 1,
        payload_json LONGTEXT NOT NULL,
        updated_by_message_id BIGINT NULL,
        updated_by_tool_request_id BIGINT NULL,
        PRIMARY KEY (conversation_id, `key`),
        CONSTRAINT fk_conversation_contexts_conversation
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        CONSTRAINT fk_conversation_contexts_message
            FOREIGN KEY (updated_by_message_id) REFERENCES messages(id) ON DELETE SET NULL,
        CONSTRAINT fk_conversation_contexts_tool_request
            FOREIGN KEY (updated_by_tool_request_id) REFERENCES tool_requests(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
]

MYSQL_INDEX_STATEMENTS = {
    "idx_identities_owner_kind": "CREATE INDEX idx_identities_owner_kind ON identities(owner_user_id, kind, disabled)",
    "idx_identities_parent": "CREATE INDEX idx_identities_parent ON identities(parent_identity_id)",
    "idx_access_groups_created_by_user": "CREATE INDEX idx_access_groups_created_by_user ON access_groups(created_by_user_id)",
    "idx_access_groups_archived": "CREATE INDEX idx_access_groups_archived ON access_groups(archived, updated_at, id)",
    "idx_access_group_users_user": "CREATE INDEX idx_access_group_users_user ON access_group_users(user_id, group_id)",
    "idx_access_group_groups_member": "CREATE INDEX idx_access_group_groups_member ON access_group_groups(member_group_id, group_id)",
    "idx_access_group_rights_target": "CREATE INDEX idx_access_group_rights_target ON access_group_rights(target_group_id, right_name, grantee_group_id)",
    "idx_access_group_rights_grantee": "CREATE INDEX idx_access_group_rights_grantee ON access_group_rights(grantee_group_id, right_name, target_group_id)",
    "idx_projects_created_by_user": "CREATE INDEX idx_projects_created_by_user ON projects(created_by_user_id)",
    "idx_projects_access_group": "CREATE INDEX idx_projects_access_group ON projects(access_group_id)",
    "idx_tree_nodes_project_parent_order": "CREATE INDEX idx_tree_nodes_project_parent_order ON tree_nodes(project_id, parent_id, sort_order, id)",
    "uq_tree_nodes_stable_id": "CREATE UNIQUE INDEX uq_tree_nodes_stable_id ON tree_nodes(stable_id)",
    "idx_tree_nodes_type": "CREATE INDEX idx_tree_nodes_type ON tree_nodes(node_type)",
    "idx_tree_nodes_access_group": "CREATE INDEX idx_tree_nodes_access_group ON tree_nodes(access_group_id)",
    "idx_projects_archived": "CREATE INDEX idx_projects_archived ON projects(archived, updated_at)",
    "idx_conversations_created_by_user": "CREATE INDEX idx_conversations_created_by_user ON conversations(created_by_user_id)",
    "idx_conversations_project_archived": "CREATE INDEX idx_conversations_project_archived ON conversations(project_id, archived, updated_at)",
    "idx_agents_archived": "CREATE INDEX idx_agents_archived ON agents(archived, updated_at, id)",
    "idx_agent_instances_conversation_order": "CREATE INDEX idx_agent_instances_conversation_order ON agent_instances(conversation_id, sort_order, id)",
    "idx_agent_instances_active": "CREATE INDEX idx_agent_instances_active ON agent_instances(conversation_id, is_active, id)",
    "idx_messages_conversation_created": "CREATE INDEX idx_messages_conversation_created ON messages(conversation_id, created_at, id)",
    "idx_messages_node_created": "CREATE INDEX idx_messages_node_created ON messages(node_id, created_at, id)",
    "idx_messages_user": "CREATE INDEX idx_messages_user ON messages(user_id, created_at, id)",
    "idx_messages_identity": "CREATE INDEX idx_messages_identity ON messages(identity_id, created_at, id)",
    "idx_conversation_summaries_conversation": "CREATE INDEX idx_conversation_summaries_conversation ON conversation_summaries(conversation_id, updated_at, id)",
    "idx_agent_response_requests_conversation": "CREATE INDEX idx_agent_response_requests_conversation ON agent_response_requests(conversation_id, updated_at, id)",
    "idx_agent_response_requests_target_status": "CREATE INDEX idx_agent_response_requests_target_status ON agent_response_requests(target_user_id, status, updated_at)",
    "idx_agent_speaking_permissions_user": "CREATE INDEX idx_agent_speaking_permissions_user ON agent_speaking_permissions(user_id, conversation_id)",
    "idx_agent_conversation_memberships_user": "CREATE INDEX idx_agent_conversation_memberships_user ON agent_conversation_memberships(user_id, node_id)",
    "idx_agent_conversation_memberships_hear": "CREATE INDEX idx_agent_conversation_memberships_hear ON agent_conversation_memberships(node_id, can_hear, user_id)",
    "idx_conversation_subscriptions_user": "CREATE INDEX idx_conversation_subscriptions_user ON conversation_subscriptions(user_id, node_id)",
    "idx_conversation_subscriptions_identity": "CREATE INDEX idx_conversation_subscriptions_identity ON conversation_subscriptions(identity_id, node_id)",
    "idx_conversation_subscriptions_node": "CREATE INDEX idx_conversation_subscriptions_node ON conversation_subscriptions(node_id, user_id)",
    "idx_app_settings_updated": "CREATE INDEX idx_app_settings_updated ON app_settings(updated_at)",
    "idx_change_events_created": "CREATE INDEX idx_change_events_created ON change_events(created_at, id)",
    "idx_tool_requests_conversation_status": "CREATE INDEX idx_tool_requests_conversation_status ON tool_requests(conversation_id, status, created_at, id)",
    "idx_tool_requests_claimed": "CREATE INDEX idx_tool_requests_claimed ON tool_requests(claimed_by_client_id, status, lease_expires_at, id)",
    "idx_tool_requests_requested_by_user": "CREATE INDEX idx_tool_requests_requested_by_user ON tool_requests(requested_by_user_id, status, created_at, id)",
    "idx_conversation_contexts_conversation": "CREATE INDEX idx_conversation_contexts_conversation ON conversation_contexts(conversation_id)",
}

SCHEMA_SQL = SQLITE_SCHEMA_SQL


def apply_schema(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        conn.executescript(SQLITE_SCHEMA_SQL)
        return

    for statement in MYSQL_SCHEMA_STATEMENTS:
        conn.execute(statement)
    for index_name, statement in MYSQL_INDEX_STATEMENTS.items():
        _ensure_mysql_index(conn, index_name=index_name, create_statement=statement)


def migrate_schema(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        _ensure_sqlite_user_role_support(conn)
        _ensure_sqlite_message_role_support(conn)
        _ensure_sqlite_column(conn, "users", "access_group_ids_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_sqlite_column(conn, "users", "credentials_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_sqlite_column(conn, "projects", "created_by_user_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "projects", "access_group_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "projects", "description", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "projects", "default_model", "TEXT NULL")
        _ensure_sqlite_column(conn, "projects", "default_response_profile", "TEXT NULL")
        _ensure_sqlite_column(conn, "projects", "default_reasoning_effort", "TEXT NULL")
        had_project_instruction_mode = "instruction_mode" in _table_columns(conn, "projects", backend="sqlite")
        _ensure_sqlite_column(conn, "projects", "instruction_text", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "projects", "instruction_mode", "TEXT NOT NULL DEFAULT 'inherit'")
        if not had_project_instruction_mode:
            _backfill_project_instruction_modes(conn)
        _ensure_sqlite_column(conn, "projects", "default_temperature", "REAL NULL")
        _ensure_sqlite_column(conn, "projects", "inherit_by_default", "INTEGER NOT NULL DEFAULT 1")
        _ensure_sqlite_column(conn, "projects", "archived", "INTEGER NOT NULL DEFAULT 0")

        _ensure_sqlite_column(conn, "tree_nodes", "access_group_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "tree_nodes", "stable_id", "TEXT NULL")
        _ensure_sqlite_column(conn, "tree_nodes", "can_have_children", "INTEGER NOT NULL DEFAULT 1")
        _ensure_sqlite_column(conn, "tree_nodes", "can_have_messages", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "tree_nodes", "is_conversation", "INTEGER NOT NULL DEFAULT 0")
        ensure_tree_node_stable_ids(conn)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_tree_nodes_stable_id ON tree_nodes(stable_id)")

        _ensure_sqlite_column(conn, "conversations", "created_by_user_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "conversations", "model", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "conversations", "system_prompt", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "conversations", "model_override", "TEXT NULL")
        _ensure_sqlite_column(conn, "conversations", "response_profile_override", "TEXT NULL")
        _ensure_sqlite_column(conn, "conversations", "reasoning_effort_override", "TEXT NULL")
        _ensure_sqlite_column(conn, "conversations", "instruction_override", "TEXT NULL")
        _ensure_sqlite_column(conn, "conversations", "temperature_override", "REAL NULL")
        _ensure_sqlite_column(conn, "conversations", "inherits_project_defaults", "INTEGER NOT NULL DEFAULT 1")
        _ensure_sqlite_column(conn, "conversations", "allow_remote_file_tools", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "conversations", "apply_global_agent_instructions", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "conversations", "disabled_global_executor_keys_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_sqlite_column(conn, "conversations", "auto_compress_enabled", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "conversations", "auto_compress_threshold_chars", "INTEGER NOT NULL DEFAULT 65536")
        _ensure_sqlite_column(conn, "conversations", "summary_agent_id", "INTEGER NULL")

        _ensure_sqlite_column(conn, "agents", "description", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "agents", "model", "TEXT NULL")
        _ensure_sqlite_column(conn, "agents", "response_profile", "TEXT NULL")
        _ensure_sqlite_column(conn, "agents", "reasoning_effort", "TEXT NULL")
        _ensure_sqlite_column(conn, "agents", "instruction_text", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "agents", "instruction_mode", "TEXT NOT NULL DEFAULT 'append'")
        _ensure_sqlite_column(conn, "agents", "temperature", "REAL NULL")
        _ensure_sqlite_column(conn, "agents", "context_window", "INTEGER NULL")
        _ensure_sqlite_column(conn, "agents", "builtin_key", "TEXT NULL")
        _ensure_sqlite_column(conn, "agents", "archived", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "agents", "created_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "agents", "updated_at", "TEXT NOT NULL DEFAULT ''")

        _ensure_sqlite_column(conn, "agent_instances", "conversation_id", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "agent_instances", "agent_id", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "agent_instances", "sort_order", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "agent_instances", "is_active", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "agent_instances", "openai_response_id", "TEXT NULL")
        _ensure_sqlite_column(conn, "agent_instances", "state_json", "TEXT NULL")
        _ensure_sqlite_column(conn, "agent_instances", "created_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "agent_instances", "updated_at", "TEXT NOT NULL DEFAULT ''")

        _ensure_sqlite_column(conn, "messages", "user_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "messages", "identity_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "messages", "identity_display_name_snapshot", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "messages", "identity_public_id_snapshot", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "messages", "identity_kind_snapshot", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "messages", "identity_link_disclosed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "messages", "hidden", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "messages", "node_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "messages", "agent_instance_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "messages", "agent_name_snapshot", "TEXT NULL")

        _ensure_sqlite_column(conn, "conversation_summaries", "manual_append_markdown", "TEXT NOT NULL DEFAULT ''")

        _ensure_sqlite_column(conn, "agent_response_requests", "host_payload_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_sqlite_column(conn, "agent_speaking_permissions", "squelch", "REAL NOT NULL DEFAULT 0.5")

        _ensure_sqlite_column(conn, "tool_requests", "conversation_id", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "tool_requests", "tool_name", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "tool_requests", "arguments_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_sqlite_column(conn, "tool_requests", "status", "TEXT NOT NULL DEFAULT 'pending'")
        _ensure_sqlite_column(conn, "tool_requests", "requested_by_user_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "tool_requests", "requested_by_client_id", "TEXT NULL")
        _ensure_sqlite_column(conn, "tool_requests", "request_message_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "tool_requests", "assistant_message_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "tool_requests", "claimed_by_client_id", "TEXT NULL")
        _ensure_sqlite_column(conn, "tool_requests", "claimed_by_name", "TEXT NULL")
        _ensure_sqlite_column(conn, "tool_requests", "claimed_by_unsafe", "INTEGER NOT NULL DEFAULT 0")
        _ensure_sqlite_column(conn, "tool_requests", "result_json", "TEXT NULL")
        _ensure_sqlite_column(conn, "tool_requests", "error_text", "TEXT NULL")
        _ensure_sqlite_column(conn, "tool_requests", "lease_expires_at", "TEXT NULL")
        _ensure_sqlite_column(conn, "tool_requests", "created_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "tool_requests", "updated_at", "TEXT NOT NULL DEFAULT ''")
    else:
        _ensure_mysql_column(conn, "users", "access_group_ids_json", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "users", "credentials_json", "LONGTEXT NULL")

        _ensure_mysql_column(conn, "identities", "parent_identity_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "identities", "description", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "identities", "metadata_json", "LONGTEXT NULL")

        _ensure_mysql_column(conn, "change_events", "origin_server_id", "VARCHAR(64) NOT NULL")
        _ensure_mysql_column(conn, "change_events", "event_name", "VARCHAR(128) NOT NULL")
        _ensure_mysql_column(conn, "change_events", "payload_json", "LONGTEXT NOT NULL")
        _ensure_mysql_column(conn, "change_events", "created_at", "VARCHAR(64) NOT NULL")

        _ensure_mysql_column(conn, "projects", "created_by_user_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "projects", "access_group_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "projects", "description", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "projects", "default_model", "VARCHAR(255) NULL")
        _ensure_mysql_column(conn, "projects", "default_response_profile", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "projects", "default_reasoning_effort", "VARCHAR(64) NULL")
        had_project_instruction_mode = "instruction_mode" in _table_columns(conn, "projects", backend="mysql")
        _ensure_mysql_column(conn, "projects", "instruction_text", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "projects", "instruction_mode", "VARCHAR(32) NOT NULL DEFAULT 'inherit'")
        if not had_project_instruction_mode:
            _backfill_project_instruction_modes(conn)
        _ensure_mysql_column(conn, "projects", "default_temperature", "DOUBLE NULL")
        _ensure_mysql_column(conn, "projects", "inherit_by_default", "TINYINT(1) NOT NULL DEFAULT 1")
        _ensure_mysql_column(conn, "projects", "archived", "TINYINT(1) NOT NULL DEFAULT 0")

        _ensure_mysql_column(conn, "tree_nodes", "access_group_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "tree_nodes", "stable_id", "VARCHAR(96) NULL")
        _ensure_mysql_column(conn, "tree_nodes", "can_have_children", "TINYINT(1) NOT NULL DEFAULT 1")
        _ensure_mysql_column(conn, "tree_nodes", "can_have_messages", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "tree_nodes", "is_conversation", "TINYINT(1) NOT NULL DEFAULT 0")
        ensure_tree_node_stable_ids(conn)

        _ensure_mysql_column(conn, "conversations", "created_by_user_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "conversations", "model", "VARCHAR(255) NOT NULL DEFAULT ''")
        _ensure_mysql_column(conn, "conversations", "system_prompt", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "conversations", "model_override", "VARCHAR(255) NULL")
        _ensure_mysql_column(conn, "conversations", "response_profile_override", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "conversations", "reasoning_effort_override", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "conversations", "instruction_override", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "conversations", "temperature_override", "DOUBLE NULL")
        _ensure_mysql_column(conn, "conversations", "inherits_project_defaults", "TINYINT(1) NOT NULL DEFAULT 1")
        _ensure_mysql_column(conn, "conversations", "allow_remote_file_tools", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "conversations", "apply_global_agent_instructions", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "conversations", "disabled_global_executor_keys_json", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "conversations", "auto_compress_enabled", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "conversations", "auto_compress_threshold_chars", "BIGINT NOT NULL DEFAULT 65536")
        _ensure_mysql_column(conn, "conversations", "summary_agent_id", "BIGINT NULL")

        _ensure_mysql_column(conn, "agents", "description", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "agents", "model", "VARCHAR(255) NULL")
        _ensure_mysql_column(conn, "agents", "response_profile", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "agents", "reasoning_effort", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "agents", "instruction_text", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "agents", "instruction_mode", "VARCHAR(32) NOT NULL DEFAULT 'append'")
        _ensure_mysql_column(conn, "agents", "temperature", "DOUBLE NULL")
        _ensure_mysql_column(conn, "agents", "context_window", "BIGINT NULL")
        _ensure_mysql_column(conn, "agents", "builtin_key", "VARCHAR(128) NULL")
        _ensure_mysql_column(conn, "agents", "archived", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "agents", "created_at", "VARCHAR(64) NOT NULL")
        _ensure_mysql_column(conn, "agents", "updated_at", "VARCHAR(64) NOT NULL")

        _ensure_mysql_column(conn, "agent_instances", "conversation_id", "BIGINT NOT NULL")
        _ensure_mysql_column(conn, "agent_instances", "agent_id", "BIGINT NOT NULL")
        _ensure_mysql_column(conn, "agent_instances", "sort_order", "BIGINT NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "agent_instances", "is_active", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "agent_instances", "openai_response_id", "VARCHAR(255) NULL")
        _ensure_mysql_column(conn, "agent_instances", "state_json", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "agent_instances", "created_at", "VARCHAR(64) NOT NULL")
        _ensure_mysql_column(conn, "agent_instances", "updated_at", "VARCHAR(64) NOT NULL")

        _ensure_mysql_column(conn, "messages", "user_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "messages", "identity_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "messages", "identity_display_name_snapshot", "VARCHAR(255) NOT NULL DEFAULT ''")
        _ensure_mysql_column(conn, "messages", "identity_public_id_snapshot", "VARCHAR(96) NOT NULL DEFAULT ''")
        _ensure_mysql_column(conn, "messages", "identity_kind_snapshot", "VARCHAR(32) NOT NULL DEFAULT ''")
        _ensure_mysql_column(conn, "messages", "identity_link_disclosed", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "messages", "hidden", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "messages", "node_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "messages", "agent_instance_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "messages", "agent_name_snapshot", "VARCHAR(255) NULL")

        _ensure_mysql_column(conn, "conversation_summaries", "manual_append_markdown", "LONGTEXT NULL")

        _ensure_mysql_column(conn, "agent_response_requests", "host_payload_json", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "agent_speaking_permissions", "squelch", "DOUBLE NOT NULL DEFAULT 0.5")

        _ensure_mysql_column(conn, "conversation_subscriptions", "identity_id", "BIGINT NULL")

        _ensure_mysql_column(conn, "tool_requests", "conversation_id", "BIGINT NOT NULL")
        _ensure_mysql_column(conn, "tool_requests", "tool_name", "VARCHAR(191) NOT NULL")
        _ensure_mysql_column(conn, "tool_requests", "arguments_json", "LONGTEXT NOT NULL")
        _ensure_mysql_column(conn, "tool_requests", "status", "VARCHAR(32) NOT NULL")
        _ensure_mysql_column(conn, "tool_requests", "requested_by_user_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "tool_requests", "requested_by_client_id", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "tool_requests", "request_message_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "tool_requests", "assistant_message_id", "BIGINT NULL")
        _ensure_mysql_column(conn, "tool_requests", "claimed_by_client_id", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "tool_requests", "claimed_by_name", "VARCHAR(191) NULL")
        _ensure_mysql_column(conn, "tool_requests", "claimed_by_unsafe", "TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_mysql_column(conn, "tool_requests", "result_json", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "tool_requests", "error_text", "LONGTEXT NULL")
        _ensure_mysql_column(conn, "tool_requests", "lease_expires_at", "VARCHAR(64) NULL")
        _ensure_mysql_column(conn, "tool_requests", "created_at", "VARCHAR(64) NOT NULL")
        _ensure_mysql_column(conn, "tool_requests", "updated_at", "VARCHAR(64) NOT NULL")
        for index_name in (
            "idx_identities_owner_kind",
            "idx_identities_parent",
            "idx_access_groups_created_by_user",
            "idx_access_groups_archived",
            "idx_access_group_users_user",
            "idx_access_group_groups_member",
            "idx_access_group_rights_target",
            "idx_access_group_rights_grantee",
            "idx_projects_created_by_user",
            "idx_projects_access_group",
            "idx_tree_nodes_access_group",
            "uq_tree_nodes_stable_id",
            "idx_change_events_created",
            "idx_conversations_created_by_user",
            "idx_agents_archived",
            "idx_agent_instances_conversation_order",
            "idx_agent_instances_active",
            "idx_messages_conversation_created",
            "idx_messages_node_created",
            "idx_messages_user",
            "idx_messages_identity",
            "idx_agent_speaking_permissions_user",
            "idx_agent_conversation_memberships_user",
            "idx_agent_conversation_memberships_hear",
            "idx_conversation_subscriptions_user",
            "idx_conversation_subscriptions_identity",
            "idx_conversation_subscriptions_node",
            "idx_tool_requests_requested_by_user",
        ):
            _ensure_mysql_index(
                conn,
                index_name=index_name,
                create_statement=MYSQL_INDEX_STATEMENTS[index_name],
            )

    user_columns = _table_columns(conn, "users", backend=backend)
    if "access_group_ids_json" in user_columns:
        conn.execute(
            """
            UPDATE users
            SET access_group_ids_json = '[]'
            WHERE access_group_ids_json IS NULL OR access_group_ids_json = ''
            """
        )
    if "credentials_json" in user_columns:
        conn.execute(
            """
            UPDATE users
            SET credentials_json = '[]'
            WHERE credentials_json IS NULL OR credentials_json = ''
            """
        )

    columns = _table_columns(conn, "conversations", backend=backend)
    if {"model", "system_prompt", "model_override", "instruction_override", "inherits_project_defaults"}.issubset(columns):
        conn.execute(
            """
            UPDATE conversations
            SET
                model_override = CASE
                    WHEN (model_override IS NULL OR model_override = '') THEN NULLIF(model, '')
                    ELSE model_override
                END,
                instruction_override = CASE
                    WHEN (instruction_override IS NULL OR instruction_override = '') THEN NULLIF(system_prompt, '')
                    ELSE instruction_override
                END,
                inherits_project_defaults = CASE
                    WHEN inherits_project_defaults = 1
                         AND (
                             ((model_override IS NULL OR model_override = '') AND NULLIF(model, '') IS NOT NULL)
                             OR ((instruction_override IS NULL OR instruction_override = '') AND NULLIF(system_prompt, '') IS NOT NULL)
                         )
                    THEN 0
                    ELSE inherits_project_defaults
                END
            """
        )
    if "disabled_global_executor_keys_json" in columns:
        conn.execute(
            """
            UPDATE conversations
            SET disabled_global_executor_keys_json = '[]'
            WHERE disabled_global_executor_keys_json IS NULL OR disabled_global_executor_keys_json = ''
            """
        )

    _ensure_builtin_default_agent(conn)
    _ensure_agent_instances(conn)


def ensure_tree_node_stable_ids(conn: object) -> int:
    if "stable_id" not in _table_columns(conn, "tree_nodes", backend=_infer_backend_for_connection(conn)):
        return 0

    rows = conn.execute(
        """
        SELECT id, stable_id
        FROM tree_nodes
        ORDER BY id ASC
        """
    ).fetchall()
    seen: set[str] = set()
    updates: list[tuple[str, int]] = []
    for row in rows:
        current = _clean_optional_text(row["stable_id"])
        if current is not None and current not in seen:
            seen.add(current)
            continue
        stable_id = _generate_unique_stable_id(seen)
        updates.append((stable_id, int(row["id"])))

    timestamp = _migration_timestamp()
    for stable_id, node_id in updates:
        conn.execute(
            """
            UPDATE tree_nodes
            SET stable_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (stable_id, timestamp, node_id),
        )
    return len(updates)


def _backfill_project_instruction_modes(conn: object) -> None:
    default_instruction_text = _app_setting_text(conn, "backend/default_instruction_text")
    if default_instruction_text:
        conn.execute(
            """
            UPDATE projects
            SET instruction_mode = 'override'
            WHERE TRIM(COALESCE(instruction_text, '')) <> ''
              AND COALESCE(instruction_text, '') <> ?
            """,
            (default_instruction_text,),
        )
        conn.execute(
            """
            UPDATE projects
            SET instruction_mode = 'inherit'
            WHERE TRIM(COALESCE(instruction_text, '')) = ''
               OR COALESCE(instruction_text, '') = ?
            """,
            (default_instruction_text,),
        )
        return
    conn.execute(
        """
        UPDATE projects
        SET instruction_mode = 'override'
        WHERE TRIM(COALESCE(instruction_text, '')) <> ''
        """
    )


def _app_setting_text(conn: object, key: str) -> str:
    try:
        row = conn.execute("SELECT value_json FROM app_settings WHERE `key` = ?", (key,)).fetchone()
    except Exception:
        return ""
    if row is None:
        return ""
    try:
        value = json.loads(str(row["value_json"]))
    except (json.JSONDecodeError, KeyError, TypeError):
        return ""
    return str(value or "").strip()


def _ensure_sqlite_column(conn: object, table_name: str, column_name: str, definition: str) -> None:
    if column_name in _table_columns(conn, table_name, backend="sqlite"):
        return
    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")


def _ensure_sqlite_user_role_support(conn: object) -> None:
    legacy_columns = _table_columns(conn, "users", backend="sqlite")
    row = conn.execute(
        """
        SELECT sql
        FROM sqlite_master
        WHERE type = 'table' AND name = 'users'
        """
    ).fetchone()
    create_sql = str(row["sql"] or "") if row is not None else ""
    if (
        "'guest'" in create_sql
        and "'executor'" in create_sql
        and "'connector'" in create_sql
        and "'agent'" in create_sql
        and "'agent_connector'" in create_sql
    ):
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("ALTER TABLE users RENAME TO users__legacy")
    conn.execute(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'agent', 'agent_connector', 'connector', 'executor', 'guest', 'user')),
            access_group_ids_json TEXT NOT NULL DEFAULT '[]',
            credentials_json TEXT NOT NULL DEFAULT '[]',
            disabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    has_access_groups = "access_group_ids_json" in legacy_columns
    has_credentials = "credentials_json" in legacy_columns
    if has_access_groups and has_credentials:
        conn.execute(
            """
            INSERT INTO users (
                id, login_name, display_name, password_hash, role,
                access_group_ids_json, credentials_json, disabled, created_at, updated_at
            )
            SELECT
                id, login_name, display_name, password_hash, role,
                COALESCE(NULLIF(access_group_ids_json, ''), '[]'),
                COALESCE(NULLIF(credentials_json, ''), '[]'),
                disabled, created_at, updated_at
            FROM users__legacy
            """
        )
    elif has_access_groups:
        conn.execute(
            """
            INSERT INTO users (
                id, login_name, display_name, password_hash, role,
                access_group_ids_json, credentials_json, disabled, created_at, updated_at
            )
            SELECT
                id, login_name, display_name, password_hash, role,
                COALESCE(NULLIF(access_group_ids_json, ''), '[]'),
                '[]',
                disabled, created_at, updated_at
            FROM users__legacy
            """
        )
    elif has_credentials:
        conn.execute(
            """
            INSERT INTO users (
                id, login_name, display_name, password_hash, role,
                access_group_ids_json, credentials_json, disabled, created_at, updated_at
            )
            SELECT
                id, login_name, display_name, password_hash, role,
                '[]',
                COALESCE(NULLIF(credentials_json, ''), '[]'),
                disabled, created_at, updated_at
            FROM users__legacy
            """
        )
    else:
        conn.execute(
            """
            INSERT INTO users (
                id, login_name, display_name, password_hash, role,
                access_group_ids_json, credentials_json, disabled, created_at, updated_at
            )
            SELECT id, login_name, display_name, password_hash, role, '[]', '[]', disabled, created_at, updated_at
            FROM users__legacy
            """
        )
    conn.execute("DROP TABLE users__legacy")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_login_name ON users(login_name)")
    conn.execute("PRAGMA foreign_keys = ON")


def _ensure_sqlite_message_role_support(conn: object) -> None:
    row = conn.execute(
        """
        SELECT sql
        FROM sqlite_master
        WHERE type = 'table' AND name = 'messages'
        """
    ).fetchone()
    create_sql = str(row["sql"] or "") if row is not None else ""
    if not create_sql or "'agent'" in create_sql:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("ALTER TABLE messages RENAME TO messages__legacy")
    conn.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL,
            node_id INTEGER NULL,
            role TEXT NOT NULL CHECK(role IN ('system', 'user', 'agent', 'assistant', 'tool')),
            content_markdown TEXT NOT NULL DEFAULT '',
            user_id INTEGER NULL,
            agent_instance_id INTEGER NULL,
            agent_name_snapshot TEXT NULL,
            content_structured_json TEXT NULL,
            status TEXT NOT NULL CHECK(status IN ('complete', 'streaming', 'error')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
            FOREIGN KEY(node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO messages (
            id, conversation_id, node_id, role, content_markdown, user_id, agent_instance_id,
            agent_name_snapshot, content_structured_json, status, created_at, updated_at
        )
        SELECT
            id, conversation_id, NULL, role, content_markdown, user_id, agent_instance_id,
            agent_name_snapshot, content_structured_json, status, created_at, updated_at
        FROM messages__legacy
        """
    )
    conn.execute("DROP TABLE messages__legacy")
    conn.execute("PRAGMA foreign_keys = ON")


def _ensure_mysql_column(conn: object, table_name: str, column_name: str, definition: str) -> None:
    if column_name in _table_columns(conn, table_name, backend="mysql"):
        return
    conn.execute(
        f"ALTER TABLE {_quote_mysql_identifier(table_name)} "
        f"ADD COLUMN {_quote_mysql_identifier(column_name)} {definition}"
    )


def _ensure_mysql_index(conn: object, *, index_name: str, create_statement: str) -> None:
    table_name, column_names = _parse_mysql_index_create_statement(create_statement)
    if table_name is not None and column_names:
        existing_columns = _table_columns(conn, table_name, backend="mysql")
        if not set(column_names).issubset(existing_columns):
            return
    if table_name is not None:
        row = conn.execute(
            """
            SELECT INDEX_NAME AS name
            FROM information_schema.statistics
            WHERE table_schema = DATABASE() AND table_name = ? AND index_name = ?
            LIMIT 1
            """,
            (table_name, index_name),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT INDEX_NAME AS name
            FROM information_schema.statistics
            WHERE table_schema = DATABASE() AND index_name = ?
            LIMIT 1
            """,
            (index_name,),
        ).fetchone()
    if row is None:
        conn.execute(create_statement)


def _ensure_builtin_default_agent(conn: object) -> int:
    row = conn.execute(
        """
        SELECT id
        FROM agents
        WHERE builtin_key = ?
        ORDER BY id ASC
        LIMIT 1
        """,
        ("default",),
    ).fetchone()
    if row is not None:
        return int(row["id"])

    timestamp = _migration_timestamp()
    cursor = conn.execute(
        """
        INSERT INTO agents (
            name, description, model, response_profile, reasoning_effort,
            instruction_text, instruction_mode, temperature, builtin_key, archived,
            created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "Default",
            "Uses the conversation's inherited or legacy base configuration.",
            None,
            None,
            None,
            "",
            "append",
            None,
            "default",
            0,
            timestamp,
            timestamp,
        ),
    )
    return int(cursor.lastrowid)


def _ensure_agent_instances(conn: object) -> None:
    conversations = conn.execute(
        """
        SELECT id, remote_conversation_id, created_at, updated_at
        FROM conversations
        ORDER BY id ASC
        """
    ).fetchall()
    for row in conversations:
        conversation_id = int(row["id"])
        remote_response_id = _clean_optional_text(row["remote_conversation_id"])
        instances = conn.execute(
            """
            SELECT id, is_active, openai_response_id
            FROM agent_instances
            WHERE conversation_id = ?
            ORDER BY sort_order ASC, id ASC
            """,
            (conversation_id,),
        ).fetchall()
        if not instances:
            continue

        active_instances = [item for item in instances if bool(item["is_active"])]
        if not active_instances:
            first_instance_id = int(instances[0]["id"])
            conn.execute(
                "UPDATE agent_instances SET is_active = 1 WHERE id = ?",
                (first_instance_id,),
            )
            active_instances = [instances[0]]

        if remote_response_id and not any(_clean_optional_text(item["openai_response_id"]) for item in instances):
            active_instance_id = int(active_instances[0]["id"])
            conn.execute(
                """
                UPDATE agent_instances
                SET openai_response_id = ?
                WHERE id = ?
                """,
                (remote_response_id, active_instance_id),
            )


def _migration_timestamp() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="milliseconds")


def _generate_unique_stable_id(seen: set[str]) -> str:
    while True:
        stable_id = generate_stable_id("node")
        if stable_id not in seen:
            seen.add(stable_id)
            return stable_id


def _infer_backend_for_connection(conn: object) -> str:
    return str(getattr(conn, "_backend", "") or "sqlite").strip().lower()


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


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
    return {str(row["name"]) for row in rows}


def _quote_mysql_identifier(value: str) -> str:
    escaped = value.replace("`", "``")
    return f"`{escaped}`"


def _parse_mysql_index_create_statement(statement: str) -> tuple[str | None, list[str]]:
    normalized = " ".join(str(statement or "").split())
    match = re.search(
        r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+[`\"]?[\w]+[`\"]?\s+ON\s+[`\"]?([\w]+)[`\"]?\s*\(([^)]+)\)",
        normalized,
        flags=re.IGNORECASE,
    )
    if match is None:
        return None, []
    table_name = str(match.group(1) or "").strip() or None
    raw_columns = str(match.group(2) or "")
    columns = [
        part.strip().strip("`").strip('"')
        for part in raw_columns.split(",")
        if part.strip()
    ]
    return table_name, columns
