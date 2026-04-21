from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QModelIndex
from PyQt6.QtWidgets import QApplication

from backend.models.project import Project
from backend.models.tree_node import TreeNode
from lib.workspace_protocol.entities import LocalAlias
from ui.tree_model import WorkspaceTreeModel


class WorkspaceTreeModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_nested_aliases_project_under_each_alias_mount(self) -> None:
        model = WorkspaceTreeModel()
        model.load(
            projects=[_project()],
            tree_nodes=[
                _node(1, "project", "Project", None),
                _node(2, "category", "A", 1),
                _node(3, "category", "B", 2),
                _node(4, "category", "C", 1),
                _node(5, "category", "C Child", 4),
                _node(6, "category", "Alias C", 2, target_node_id=4),
                _node(7, "category", "Alias A 1", 1, target_node_id=2),
                _node(8, "category", "Alias A 2", 1, target_node_id=2),
                _node(9, "category", "Legacy Alias C", 7, target_node_id=4),
                _node(10, "category", "Copied Alias C", 7, target_node_id=6),
            ],
            conversations_by_tree_node={},
        )

        a_index = model.index_for_node_id(2)
        self.assertEqual(_child_titles(model, a_index), ["B", "Alias C", "Legacy Alias C", "Copied Alias C"])
        copied_alias_c_index = _child_index_by_title(model, a_index, "Copied Alias C")
        self.assertTrue(copied_alias_c_index.isValid())
        self.assertEqual(_child_titles(model, copied_alias_c_index), ["C Child"])

        for alias_node_id in (7, 8):
            alias_index = model.index_for_node_id(alias_node_id)
            self.assertEqual(_child_titles(model, alias_index), ["B", "Alias C", "Legacy Alias C", "Copied Alias C"])
            alias_c_index = _child_index_by_title(model, alias_index, "Alias C")
            self.assertTrue(alias_c_index.isValid())
            self.assertEqual(_child_titles(model, alias_c_index), ["C Child"])
            legacy_alias_c_index = _child_index_by_title(model, alias_index, "Legacy Alias C")
            self.assertTrue(legacy_alias_c_index.isValid())
            self.assertEqual(_child_titles(model, legacy_alias_c_index), ["C Child"])
            copied_alias_c_index = _child_index_by_title(model, alias_index, "Copied Alias C")
            self.assertTrue(copied_alias_c_index.isValid())
            self.assertEqual(_child_titles(model, copied_alias_c_index), ["C Child"])

    def test_remote_directory_can_lazy_replace_children(self) -> None:
        model = WorkspaceTreeModel()
        model.load(
            projects=[_project()],
            tree_nodes=[
                _node(1, "project", "Project", None),
                _node(2, "remote_alias", "Files", 1, metadata={"read_only": True}),
                _node(
                    "127.0.0.1:9100/src",
                    "category",
                    "src",
                    2,
                    metadata={"connector": "directory", "read_only": True, "remote_child_count": 1},
                ),
            ],
            conversations_by_tree_node={},
        )

        src_index = model.index_for_node_id("127.0.0.1:9100/src")
        self.assertTrue(model.hasChildren(src_index))
        self.assertTrue(model.should_fetch_children(src_index))

        model.replace_children(
            "127.0.0.1:9100/src",
            [
                _node(
                    "127.0.0.1:9100/src/app.py",
                    "file",
                    "app.py",
                    "127.0.0.1:9100/src",
                    metadata={"connector": "directory", "read_only": True},
                )
            ],
        )

        self.assertEqual(_child_titles(model, src_index), ["app.py"])
        self.assertFalse(model.should_fetch_children(src_index))


def _project() -> Project:
    return Project(
        id=1,
        name="Project",
        description="",
        default_model=None,
        default_response_profile=None,
        default_reasoning_effort=None,
        instruction_text="",
        default_temperature=None,
        inherit_by_default=True,
        archived=False,
        created_at="",
        updated_at="",
    )


def _node(
    node_id: object,
    node_type: str,
    title: str,
    parent_id: object | None,
    *,
    target_node_id: int | None = None,
    metadata: dict[str, object] | None = None,
) -> TreeNode:
    return TreeNode(
        id=node_id,
        stable_id=f"node_{node_id}",
        project_id=1,
        parent_id=parent_id,
        node_type=node_type,
        title=title,
        sort_order=int(node_id) if isinstance(node_id, int) else 0,
        local_alias=LocalAlias(target_node_id=target_node_id) if target_node_id is not None else None,
        metadata_json=metadata or {},
        created_at="",
        updated_at="",
    )


def _child_titles(model: WorkspaceTreeModel, parent: QModelIndex) -> list[str]:
    return [
        str(model.data(model.index(row, 0, parent)))
        for row in range(model.rowCount(parent))
    ]


def _child_index_by_title(model: WorkspaceTreeModel, parent: QModelIndex, title: str) -> QModelIndex:
    for row in range(model.rowCount(parent)):
        index = model.index(row, 0, parent)
        if model.data(index) == title:
            return index
    return QModelIndex()


if __name__ == "__main__":
    unittest.main()
