from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from PyQt6.QtCore import QAbstractItemModel, QModelIndex, Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication, QStyle

from backend.models.conversation import Conversation
from backend.models.project import Project
from backend.models.tree_node import TreeNode


@dataclass(slots=True)
class TreeItem:
    node: TreeNode | None = None
    project: Project | None = None
    conversation: Conversation | None = None
    parent: "TreeItem | None" = None
    children: list["TreeItem"] = field(default_factory=list)

    def row(self) -> int:
        if self.parent is None:
            return 0
        return self.parent.children.index(self)

    @property
    def title(self) -> str:
        if self.conversation is not None:
            return self.conversation.title
        if self.node is not None:
            return self.node.title
        return ""


class WorkspaceTreeModel(QAbstractItemModel):
    NODE_ID_ROLE = Qt.ItemDataRole.UserRole + 1
    NODE_TYPE_ROLE = Qt.ItemDataRole.UserRole + 2
    PROJECT_ID_ROLE = Qt.ItemDataRole.UserRole + 3
    CONVERSATION_ID_ROLE = Qt.ItemDataRole.UserRole + 4

    def __init__(self) -> None:
        super().__init__()
        self._root = TreeItem()
        self._node_lookup: dict[int, TreeItem] = {}
        self._projects: dict[int, Project] = {}
        self._icons = self._build_icons()

    def load(
        self,
        *,
        projects: list[Project],
        tree_nodes: list[TreeNode],
        conversations_by_tree_node: dict[int, Conversation],
    ) -> None:
        self.beginResetModel()
        self._root = TreeItem()
        self._node_lookup.clear()
        self._projects = {project.id: project for project in projects}

        items_by_id: dict[int, TreeItem] = {}
        sorted_nodes = sorted(tree_nodes, key=lambda item: (item.project_id, item.parent_id or 0, item.sort_order, item.id))
        for node in sorted_nodes:
            item = TreeItem(
                node=node,
                project=self._projects.get(node.project_id),
                conversation=conversations_by_tree_node.get(node.id),
                parent=None,
            )
            items_by_id[node.id] = item
            self._node_lookup[node.id] = item

        for node in sorted_nodes:
            item = items_by_id[node.id]
            if node.parent_id is None:
                item.parent = self._root
                self._root.children.append(item)
                continue
            parent = items_by_id.get(node.parent_id)
            if parent is None:
                item.parent = self._root
                self._root.children.append(item)
                continue
            item.parent = parent
            parent.children.append(item)

        self._root.children.sort(key=lambda item: (item.node.sort_order if item.node else 0, item.title.lower()))
        for item in list(items_by_id.values()):
            item.children.sort(key=lambda child: (child.node.sort_order if child.node else 0, child.title.lower()))
        self.endResetModel()

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 1

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        item = self._item_from_index(parent)
        return len(item.children)

    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if not self.hasIndex(row, column, parent):
            return QModelIndex()
        parent_item = self._item_from_index(parent)
        child_item = parent_item.children[row]
        return self.createIndex(row, column, child_item)

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        item = self._item_from_index(index)
        parent_item = item.parent
        if parent_item is None or parent_item is self._root:
            return QModelIndex()
        return self.createIndex(parent_item.row(), 0, parent_item)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        item = self._item_from_index(index)
        node = item.node
        if node is None:
            return None
        if role in {Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole}:
            return item.title
        if role == Qt.ItemDataRole.DecorationRole:
            return self._icons.get(node.node_type)
        if role == self.NODE_ID_ROLE:
            return node.id
        if role == self.NODE_TYPE_ROLE:
            return node.node_type
        if role == self.PROJECT_ID_ROLE:
            return node.project_id
        if role == self.CONVERSATION_ID_ROLE and item.conversation is not None:
            return item.conversation.id
        if role == Qt.ItemDataRole.ToolTipRole:
            return item.title
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole and section == 0:
            return "Workspace"
        return None

    def node_from_index(self, index: QModelIndex) -> TreeNode | None:
        if not index.isValid():
            return None
        return self._item_from_index(index).node

    def conversation_from_index(self, index: QModelIndex) -> Conversation | None:
        if not index.isValid():
            return None
        return self._item_from_index(index).conversation

    def index_for_node_id(self, node_id: int) -> QModelIndex:
        item = self._node_lookup.get(node_id)
        if item is None or item.parent is None:
            return QModelIndex()
        return self.createIndex(item.row(), 0, item)

    def all_node_ids(self) -> list[int]:
        return list(self._node_lookup)

    def _item_from_index(self, index: QModelIndex) -> TreeItem:
        if index.isValid():
            item = index.internalPointer()
            if isinstance(item, TreeItem):
                return item
        return self._root

    @staticmethod
    def _build_icons() -> dict[str, QIcon]:
        style = QApplication.style()
        if style is None:
            return {}
        return {
            "project": style.standardIcon(QStyle.StandardPixmap.SP_DriveHDIcon),
            "category": style.standardIcon(QStyle.StandardPixmap.SP_DirClosedIcon),
            "conversation": style.standardIcon(QStyle.StandardPixmap.SP_FileIcon),
        }
