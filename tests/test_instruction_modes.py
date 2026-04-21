from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.auth import reset_current_user, set_current_user
from backend.container import build_backend_services
from backend.data.db import Database
from backend.services.workspace_access import PERSONAL_PROJECT_NAME, TOP_PROJECT_NAME
from lib.workspace_protocol.entities import CATEGORY_SETTINGS_KEY


class InstructionModeTests(unittest.TestCase):
    def test_global_defaults_are_stored_on_top_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            top_project = next(
                project
                for project in backend.project_repository.list_all(include_archived=True)
                if project.name == TOP_PROJECT_NAME
            )

            backend.settings_service.set_default_model("gpt-5-mini")
            backend.settings_service.set_default_response_profile("fast")
            backend.settings_service.set_default_reasoning_effort("high")
            backend.settings_service.set_default_instruction_text("Global rules")
            backend.settings_service.set_default_temperature(0.4)
            backend.settings_service.set_new_conversations_inherit_project_settings(False)

            updated = backend.project_repository.get(top_project.id)
            assert updated is not None
            self.assertEqual(updated.default_model, "gpt-5-mini")
            self.assertEqual(updated.default_response_profile, "fast")
            self.assertEqual(updated.default_reasoning_effort, "high")
            self.assertEqual(updated.instruction_text, "Global rules")
            self.assertEqual(updated.default_temperature, 0.4)
            self.assertFalse(updated.inherit_by_default)

            self.assertEqual(backend.settings_service.get_default_model(), "gpt-5-mini")
            self.assertEqual(backend.settings_service.get_default_response_profile(), "fast")
            self.assertEqual(backend.settings_service.get_default_reasoning_effort(), "high")
            self.assertEqual(backend.settings_service.get_default_instruction_text(), "Global rules")
            self.assertEqual(backend.settings_service.get_default_temperature(), 0.4)
            self.assertFalse(backend.settings_service.should_new_conversations_inherit_project_settings())

    def test_project_instruction_modes_inherit_append_and_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="admin",
                display_name="Admin",
                password_hash="",
                role="admin",
            )
            token = set_current_user(admin)
            try:
                backend.settings_service.set_default_instruction_text("Global rules")
                project, root_node = backend.workspace_service.create_project(PERSONAL_PROJECT_NAME, "")
                _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                    root_node.id,
                    title="chat",
                )

                inherited = backend.conversation_service.get_inherited_defaults_config(conversation.id)
                self.assertEqual(project.instruction_mode, "inherit")
                self.assertEqual(project.instruction_text, "Global rules")
                self.assertEqual(inherited.instruction_text, "Global rules")

                backend.workspace_service.update_project_settings(
                    project.id,
                    name=project.name,
                    description=project.description,
                    default_model=project.default_model,
                    default_response_profile=project.default_response_profile,
                    default_reasoning_effort=project.default_reasoning_effort,
                    instruction_text="Global rules",
                    instruction_mode="append",
                    default_temperature=project.default_temperature,
                    inherit_by_default=project.inherit_by_default,
                    archived=project.archived,
                )
                deduped = backend.conversation_service.get_inherited_defaults_config(conversation.id)
                self.assertEqual(deduped.instruction_text, "Global rules")

                backend.workspace_service.update_project_settings(
                    project.id,
                    name=project.name,
                    description=project.description,
                    default_model=project.default_model,
                    default_response_profile=project.default_response_profile,
                    default_reasoning_effort=project.default_reasoning_effort,
                    instruction_text="Project rules",
                    instruction_mode="append",
                    default_temperature=project.default_temperature,
                    inherit_by_default=project.inherit_by_default,
                    archived=project.archived,
                )
                appended = backend.conversation_service.get_inherited_defaults_config(conversation.id)
                self.assertEqual(appended.instruction_text, "Project rules")

                backend.workspace_service.update_project_settings(
                    project.id,
                    name=project.name,
                    description=project.description,
                    default_model=project.default_model,
                    default_response_profile=project.default_response_profile,
                    default_reasoning_effort=project.default_reasoning_effort,
                    instruction_text="Project only",
                    instruction_mode="override",
                    default_temperature=project.default_temperature,
                    inherit_by_default=project.inherit_by_default,
                    archived=project.archived,
                )
                overwritten = backend.conversation_service.get_inherited_defaults_config(conversation.id)
                self.assertEqual(overwritten.instruction_text, "Project only")
            finally:
                reset_current_user(token)

    def test_category_inherit_is_default_and_legacy_text_keeps_overwrite_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="admin",
                display_name="Admin",
                password_hash="",
                role="admin",
            )
            token = set_current_user(admin)
            try:
                backend.settings_service.set_default_instruction_text("Global rules")
                _project, root_node = backend.workspace_service.create_project(PERSONAL_PROJECT_NAME, "")

                inherited_category = backend.workspace_service.create_category(
                    root_node.id,
                    title="Inherited",
                    instruction_text="Ignored while inherited",
                )
                _, inherited_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                    inherited_category.id,
                    title="inherited chat",
                )
                inherited = backend.conversation_service.get_inherited_defaults_config(inherited_conversation.id)
                self.assertEqual(inherited.instruction_text, "Global rules")
                inherited_summary = backend.workspace_service.get_category_summary(inherited_category.id)
                self.assertEqual(inherited_summary.settings.instruction_mode, "inherit")
                self.assertEqual(inherited_summary.instruction_preview, "Global rules")

                legacy_category = backend.tree_repository.create(
                    project_id=root_node.project_id,
                    parent_id=root_node.id,
                    node_type="category",
                    title="Legacy",
                    metadata_json={CATEGORY_SETTINGS_KEY: {"instruction_text": "Legacy category rules"}},
                )
                _, legacy_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                    legacy_category.id,
                    title="legacy chat",
                )
                legacy = backend.conversation_service.get_inherited_defaults_config(legacy_conversation.id)
                self.assertEqual(legacy.instruction_text, "Legacy category rules")
            finally:
                reset_current_user(token)

    def test_category_instruction_modes_append_dedupe_and_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="admin",
                display_name="Admin",
                password_hash="",
                role="admin",
            )
            token = set_current_user(admin)
            try:
                backend.settings_service.set_default_instruction_text("Global rules")
                _project, root_node = backend.workspace_service.create_project(PERSONAL_PROJECT_NAME, "")

                category = backend.workspace_service.create_category(
                    root_node.id,
                    title="Category",
                    instruction_text="Global rules",
                    instruction_mode="append",
                )
                _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                    category.id,
                    title="category chat",
                )

                deduped = backend.conversation_service.get_inherited_defaults_config(conversation.id)
                self.assertEqual(deduped.instruction_text, "Global rules")
                self.assertEqual(backend.workspace_service.get_category_summary(category.id).instruction_preview, "Global rules")

                category = backend.workspace_service.update_category_settings(
                    category.id,
                    title=category.title,
                    description="",
                    default_model=None,
                    default_response_profile=None,
                    default_reasoning_effort=None,
                    instruction_text="Category rules",
                    instruction_mode="append",
                    default_temperature=None,
                    can_read_parent_memories=True,
                )
                appended = backend.conversation_service.get_inherited_defaults_config(conversation.id)
                self.assertEqual(appended.instruction_text, "Global rules\n\nCategory rules")
                self.assertEqual(
                    backend.workspace_service.get_category_summary(category.id).instruction_preview,
                    "Global rules Category rules",
                )

                backend.workspace_service.update_category_settings(
                    category.id,
                    title=category.title,
                    description="",
                    default_model=None,
                    default_response_profile=None,
                    default_reasoning_effort=None,
                    instruction_text="Category only",
                    instruction_mode="override",
                    default_temperature=None,
                    can_read_parent_memories=True,
                )
                overwritten = backend.conversation_service.get_inherited_defaults_config(conversation.id)
                self.assertEqual(overwritten.instruction_text, "Category only")
                self.assertEqual(
                    backend.workspace_service.get_category_summary(category.id).instruction_preview,
                    "Category only",
                )
            finally:
                reset_current_user(token)

    def test_legacy_project_instruction_modes_are_backfilled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE app_settings (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE projects (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        created_by_user_id INTEGER NULL,
                        default_model TEXT NULL,
                        default_response_profile TEXT NULL,
                        default_reasoning_effort TEXT NULL,
                        instruction_text TEXT NOT NULL DEFAULT '',
                        default_temperature REAL NULL,
                        inherit_by_default INTEGER NOT NULL DEFAULT 1,
                        archived INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "INSERT INTO app_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                    ("backend/default_instruction_text", json.dumps("Global rules"), "then"),
                )
                conn.execute(
                    """
                    INSERT INTO projects (
                        name, description, created_by_user_id, default_model, default_response_profile,
                        default_reasoning_effort, instruction_text, default_temperature, inherit_by_default,
                        archived, created_at, updated_at
                    )
                    VALUES (?, '', NULL, NULL, NULL, NULL, ?, NULL, 1, 0, 'then', 'then')
                    """,
                    ("Copied Global", "Global rules"),
                )
                conn.execute(
                    """
                    INSERT INTO projects (
                        name, description, created_by_user_id, default_model, default_response_profile,
                        default_reasoning_effort, instruction_text, default_temperature, inherit_by_default,
                        archived, created_at, updated_at
                    )
                    VALUES (?, '', NULL, NULL, NULL, NULL, ?, NULL, 1, 0, 'then', 'then')
                    """,
                    ("Custom", "Custom rules"),
                )
                conn.commit()
            finally:
                conn.close()

            Database(db_path).initialize()

            conn = sqlite3.connect(db_path)
            try:
                rows = dict(conn.execute("SELECT name, instruction_mode FROM projects").fetchall())
            finally:
                conn.close()
            self.assertEqual(rows["Copied Global"], "inherit")
            self.assertEqual(rows["Custom"], "override")


if __name__ == "__main__":
    unittest.main()
