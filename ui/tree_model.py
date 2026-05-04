from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from PyQt6.QtCore import QAbstractItemModel, QMimeData, QModelIndex, Qt, pyqtSignal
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
    key_parts: tuple[str, ...] = field(default_factory=tuple)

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
    MIME_NODE_ID = "application/x-aifw-tree-node-id"
    SORT_MODE_DEFAULT = "manual"
    SORT_MODE_LABELS = {
        "manual": "Manual",
        "name": "Name",
        "updated": "Date Modified",
        "created": "Date Created",
        "type": "Type",
    }

    categoryDropped = pyqtSignal(object, object)

    def __init__(self) -> None:
        super().__init__()
        self._root = TreeItem()
        self._node_lookup: dict[str, TreeItem] = {}
        self._item_lookup: dict[str, TreeItem] = {}
        self._projects: dict[int, Project] = {}
        self._show_hidden = False
        self._sort_mode = self.SORT_MODE_DEFAULT
        self._icons = self._build_icons()

    def load(
        self,
        *,
        projects: list[Project],
        tree_nodes: list[TreeNode],
        conversations_by_tree_node: dict[object, Conversation],
        show_hidden: bool = False,
        sort_mode: str = SORT_MODE_DEFAULT,
    ) -> None:
        self.beginResetModel()
        self._root = TreeItem()
        self._node_lookup.clear()
        self._item_lookup.clear()
        self._projects = {project.id: project for project in projects}
        self._show_hidden = show_hidden
        self._sort_mode = self.normalize_sort_mode(sort_mode)
        if not show_hidden:
            tree_nodes = self._without_hidden_subtrees(tree_nodes)

        items_by_id: dict[str, TreeItem] = {}
        sorted_nodes = sorted(
            tree_nodes,
            key=lambda item: (
                item.project_id,
                "" if item.parent_id is None else str(item.parent_id),
                item.sort_order,
                str(item.id),
            ),
        )
        for node in sorted_nodes:
            node_key = str(node.id)
            item = TreeItem(
                node=node,
                project=self._projects.get(node.project_id),
                conversation=conversations_by_tree_node.get(node.id) or conversations_by_tree_node.get(node_key),
                parent=None,
            )
            items_by_id[node_key] = item
            self._node_lookup[node_key] = item

        for node in sorted_nodes:
            item = items_by_id[str(node.id)]
            if node.parent_id is None:
                item.parent = self._root
                self._root.children.append(item)
                continue
            parent = items_by_id.get(str(node.parent_id))
            if parent is None:
                item.parent = self._root
                self._root.children.append(item)
                continue
            item.parent = parent
            parent.children.append(item)

        self._sort_tree(self._root)
        self._assign_item_keys(self._root)
        alias_overlay_children_by_target_id = self._alias_overlay_children_by_target_id(items_by_id)
        self._attach_alias_overlay_children(items_by_id, alias_overlay_children_by_target_id)
        self._attach_local_alias_children(items_by_id, alias_overlay_children_by_target_id)
        self.endResetModel()

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 1

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        item = self._item_from_index(parent)
        return len(item.children)

    def hasChildren(self, parent: QModelIndex = QModelIndex()) -> bool:
        item = self._item_from_index(parent)
        if item.children:
            return True
        node = item.node
        if node is None:
            return bool(self._root.children)
        if node.remote_alias is not None:
            return True
        return self._remote_child_count(node) > 0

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
            if node.remote_alias is not None:
                alias = node.remote_alias
                return f"{item.title} (remote {alias.host}:{alias.port}{alias.path})"
            if node.local_alias is not None:
                return f"{item.title} (alias)"
            return item.title
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        node = self._item_from_index(index).node
        if node is None:
            return flags
        is_read_only = bool(node.metadata_json.get("read_only"))
        if node.can_have_children and node.local_alias is None and not is_read_only:
            flags |= Qt.ItemFlag.ItemIsDragEnabled
        if node.can_have_children and not is_read_only:
            flags |= Qt.ItemFlag.ItemIsDropEnabled
        return flags

    def supportedDragActions(self) -> Qt.DropAction:
        return Qt.DropAction.CopyAction | Qt.DropAction.MoveAction

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.CopyAction | Qt.DropAction.MoveAction

    def mimeTypes(self) -> list[str]:
        return [self.MIME_NODE_ID]

    def mimeData(self, indexes: list[QModelIndex]) -> QMimeData:
        mime_data = QMimeData()
        for index in indexes:
            if not index.isValid() or index.column() != 0:
                continue
            node = self.node_from_index(index)
            if node is None or not node.can_have_children or node.local_alias is not None:
                continue
            mime_data.setData(self.MIME_NODE_ID, str(node.id).encode("utf-8"))
            break
        return mime_data

    def canDropMimeData(
        self,
        data: QMimeData,
        action: Qt.DropAction,
        row: int,
        column: int,
        parent: QModelIndex,
    ) -> bool:
        del row
        if column > 0 or action not in {
            Qt.DropAction.IgnoreAction,
            Qt.DropAction.CopyAction,
            Qt.DropAction.MoveAction,
        }:
            return False
        source_node_id = self._node_id_from_mime(data)
        target_node = self.node_from_index(parent)
        if source_node_id is None or target_node is None:
            return False
        if bool(target_node.metadata_json.get("read_only")):
            return False
        return target_node.can_have_children and source_node_id != target_node.id

    def dropMimeData(
        self,
        data: QMimeData,
        action: Qt.DropAction,
        row: int,
        column: int,
        parent: QModelIndex,
    ) -> bool:
        if action == Qt.DropAction.IgnoreAction or not self.canDropMimeData(data, action, row, column, parent):
            return False
        source_node_id = self._node_id_from_mime(data)
        target_node = self.node_from_index(parent)
        if source_node_id is None or target_node is None:
            return False
        self.categoryDropped.emit(source_node_id, target_node.id)
        return True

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

    def index_for_node_id(self, node_id: object) -> QModelIndex:
        item = self._node_lookup.get(str(node_id))
        if item is None or item.parent is None:
            return QModelIndex()
        return self.createIndex(item.row(), 0, item)

    def index_for_item_key(self, item_key: object) -> QModelIndex:
        item = self._item_lookup.get(str(item_key))
        if item is None:
            return self.index_for_node_id(item_key)
        if item.parent is None:
            return QModelIndex()
        return self.createIndex(item.row(), 0, item)

    def item_key_from_index(self, index: QModelIndex) -> str | None:
        if not index.isValid():
            return None
        item = self._item_from_index(index)
        if item.node is None:
            return None
        return self._item_key(item.key_parts)

    def all_node_ids(self) -> list[object]:
        return list(self._node_lookup)

    def should_fetch_children(self, index: QModelIndex) -> bool:
        item = self._item_from_index(index)
        node = item.node
        if node is None:
            return False
        if node.remote_alias is not None:
            return not item.children
        expected = self._remote_child_count(node)
        return expected > len(item.children)

    def replace_children(
        self,
        parent_node_id: object,
        tree_nodes: list[TreeNode],
        conversations_by_tree_node: dict[object, Conversation] | None = None,
    ) -> None:
        parent_item = self._node_lookup.get(str(parent_node_id))
        if parent_item is None:
            return
        if parent_item.children:
            self.beginRemoveRows(self.index_for_node_id(parent_node_id), 0, len(parent_item.children) - 1)
            for child in list(parent_item.children):
                self._remove_lookup_recursive(child)
            parent_item.children.clear()
            self.endRemoveRows()
        if not self._show_hidden:
            tree_nodes = self._without_hidden_subtrees(tree_nodes)
        if not tree_nodes:
            return

        parent_index = self.index_for_node_id(parent_node_id)
        conversations = conversations_by_tree_node or {}
        items = [
            TreeItem(
                node=node,
                project=self._projects.get(node.project_id),
                conversation=conversations.get(node.id) or conversations.get(str(node.id)),
                parent=parent_item,
                key_parts=(*parent_item.key_parts, str(node.id)),
            )
            for node in tree_nodes
        ]
        self._sort_items(items)
        self.beginInsertRows(parent_index, 0, len(items) - 1)
        for item in items:
            if item.node is None:
                continue
            node_key = str(item.node.id)
            parent_item.children.append(item)
            self._node_lookup[node_key] = item
            self._item_lookup[self._item_key(item.key_parts)] = item
        self.endInsertRows()

    def _item_from_index(self, index: QModelIndex) -> TreeItem:
        if index.isValid():
            item = index.internalPointer()
            if isinstance(item, TreeItem):
                return item
        return self._root

    @classmethod
    def normalize_sort_mode(cls, sort_mode: object) -> str:
        normalized = str(sort_mode or "").strip().lower()
        if normalized in cls.SORT_MODE_LABELS:
            return normalized
        return cls.SORT_MODE_DEFAULT

    def _sort_tree(self, parent: TreeItem) -> None:
        self._sort_items(parent.children)
        for child in parent.children:
            self._sort_tree(child)

    def _sort_items(self, items: list[TreeItem]) -> None:
        mode = self._sort_mode
        if mode == "name":
            items.sort(
                key=lambda item: (item.title.lower(), self._node_type_key(item), self._node_id_key(item))
            )
            return
        if mode == "updated":
            items.sort(key=lambda item: (item.title.lower(), self._node_id_key(item)))
            items.sort(key=lambda item: self._timestamp_key(item, "updated_at"), reverse=True)
            return
        if mode == "created":
            items.sort(key=lambda item: (item.title.lower(), self._node_id_key(item)))
            items.sort(key=lambda item: self._timestamp_key(item, "created_at"), reverse=True)
            return
        if mode == "type":
            items.sort(
                key=lambda item: (self._node_type_key(item), item.title.lower(), self._node_id_key(item))
            )
            return
        items.sort(
            key=lambda item: (
                item.node.sort_order if item.node else 0,
                item.title.lower(),
                self._node_id_key(item),
            )
        )

    @staticmethod
    def _node_id_key(item: TreeItem) -> str:
        return "" if item.node is None else str(item.node.id)

    @staticmethod
    def _node_type_key(item: TreeItem) -> str:
        return "" if item.node is None else str(item.node.node_type)

    @staticmethod
    def _timestamp_key(item: TreeItem, field_name: str) -> str:
        if item.node is None:
            return ""
        return str(getattr(item.node, field_name, "") or "")

    def _remove_lookup_recursive(self, item: TreeItem) -> None:
        if item.node is not None:
            self._node_lookup.pop(str(item.node.id), None)
        self._item_lookup.pop(self._item_key(item.key_parts), None)
        for child in item.children:
            self._remove_lookup_recursive(child)

    def _assign_item_keys(self, parent: TreeItem) -> None:
        for child in parent.children:
            if child.node is None:
                continue
            child.key_parts = (*parent.key_parts, str(child.node.id))
            self._item_lookup[self._item_key(child.key_parts)] = child
            self._assign_item_keys(child)

    @staticmethod
    def _item_key(parts: tuple[str, ...]) -> str:
        return json.dumps(list(parts), separators=(",", ":"))

    @staticmethod
    def _remote_child_count(node: TreeNode) -> int:
        try:
            return int(node.metadata_json.get("remote_child_count") or 0)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _without_hidden_subtrees(cls, tree_nodes: list[TreeNode]) -> list[TreeNode]:
        hidden_ids: set[str] = set()
        pending = True
        while pending:
            pending = False
            for node in tree_nodes:
                node_id = str(node.id)
                parent_hidden = node.parent_id is not None and str(node.parent_id) in hidden_ids
                if (cls._node_hidden(node) or parent_hidden) and node_id not in hidden_ids:
                    hidden_ids.add(node_id)
                    pending = True
        return [node for node in tree_nodes if str(node.id) not in hidden_ids]

    @staticmethod
    def _node_hidden(node: TreeNode) -> bool:
        if bool(getattr(node, "hidden", False)):
            return True
        value = node.metadata_json.get("hidden")
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    def _attach_local_alias_children(
        self,
        items_by_id: dict[str, TreeItem],
        alias_overlay_children_by_target_id: dict[str, list[TreeItem]],
    ) -> None:
        for item in list(items_by_id.values()):
            node = item.node
            if node is None or node.local_alias is None:
                continue
            target = items_by_id.get(str(node.local_alias.target_node_id))
            if target is None:
                continue
            existing_child_ids = {str(child.node.id) for child in item.children if child.node is not None}
            self._clone_children(
                source=target,
                parent=item,
                items_by_id=items_by_id,
                alias_overlay_children_by_target_id=alias_overlay_children_by_target_id,
                seen_node_ids={str(node.id), str(target.node.id) if target.node else "", *existing_child_ids},
            )
            self._sort_items(item.children)

    def _clone_children(
        self,
        *,
        source: TreeItem,
        parent: TreeItem,
        items_by_id: dict[str, TreeItem],
        alias_overlay_children_by_target_id: dict[str, list[TreeItem]],
        seen_node_ids: set[str],
    ) -> None:
        for child in self._effective_children(source, items_by_id, alias_overlay_children_by_target_id):
            if child.node is None:
                continue
            if str(child.node.id) in seen_node_ids:
                continue
            clone = TreeItem(
                node=child.node,
                project=child.project,
                conversation=child.conversation,
                parent=parent,
                key_parts=(*parent.key_parts, str(child.node.id)),
            )
            parent.children.append(clone)
            self._item_lookup[self._item_key(clone.key_parts)] = clone
            child_source = self._projection_source_for(child, items_by_id)
            next_seen = {*seen_node_ids, str(child.node.id)}
            if child_source.node is not None and str(child_source.node.id) in next_seen:
                if child_source is not child:
                    continue
            self._clone_children(
                source=child_source,
                parent=clone,
                items_by_id=items_by_id,
                alias_overlay_children_by_target_id=alias_overlay_children_by_target_id,
                seen_node_ids=next_seen | ({str(child_source.node.id)} if child_source.node is not None else set()),
            )
        self._sort_items(parent.children)

    def _attach_alias_overlay_children(
        self,
        items_by_id: dict[str, TreeItem],
        alias_overlay_children_by_target_id: dict[str, list[TreeItem]],
    ) -> None:
        for target_id, overlay_children in alias_overlay_children_by_target_id.items():
            parent = items_by_id.get(target_id)
            if parent is None:
                continue
            existing_child_ids = {str(child.node.id) for child in parent.children if child.node is not None}
            for child in overlay_children:
                if child.node is None or str(child.node.id) in existing_child_ids:
                    continue
                clone = TreeItem(
                    node=child.node,
                    project=child.project,
                    conversation=child.conversation,
                    parent=parent,
                    key_parts=(*parent.key_parts, str(child.node.id)),
                )
                parent.children.append(clone)
                self._item_lookup[self._item_key(clone.key_parts)] = clone
                child_source = self._projection_source_for(child, items_by_id)
                next_seen = {str(target_id), str(child.node.id)}
                self._clone_children(
                    source=child_source,
                    parent=clone,
                    items_by_id=items_by_id,
                    alias_overlay_children_by_target_id=alias_overlay_children_by_target_id,
                    seen_node_ids=next_seen | ({str(child_source.node.id)} if child_source.node is not None else set()),
                )
                existing_child_ids.add(str(child.node.id))
            self._sort_items(parent.children)

    @staticmethod
    def _alias_overlay_children_by_target_id(items_by_id: dict[str, TreeItem]) -> dict[str, list[TreeItem]]:
        overlay_children_by_target_id: dict[str, list[TreeItem]] = {}
        for item in items_by_id.values():
            node = item.node
            if node is None or node.local_alias is None:
                continue
            alias_children = [
                child
                for child in item.children
                if child.node is not None
            ]
            if alias_children:
                overlay_children_by_target_id.setdefault(str(node.local_alias.target_node_id), []).extend(alias_children)
        return overlay_children_by_target_id

    @staticmethod
    def _projected_children(
        source: TreeItem,
        alias_overlay_children_by_target_id: dict[str, list[TreeItem]],
    ) -> list[TreeItem]:
        children = list(source.children)
        node = source.node
        if node is None:
            return children
        seen_child_ids = {str(child.node.id) for child in children if child.node is not None}
        for child in alias_overlay_children_by_target_id.get(str(node.id), []):
            if child.node is None or str(child.node.id) in seen_child_ids:
                continue
            children.append(child)
            seen_child_ids.add(str(child.node.id))
        return children

    def _effective_children(
        self,
        source: TreeItem,
        items_by_id: dict[str, TreeItem],
        alias_overlay_children_by_target_id: dict[str, list[TreeItem]],
    ) -> list[TreeItem]:
        projected_source = self._projection_source_for(source, items_by_id)
        return self._projected_children(projected_source, alias_overlay_children_by_target_id)

    @staticmethod
    def _projection_source_for(item: TreeItem, items_by_id: dict[str, TreeItem]) -> TreeItem:
        node = item.node
        if node is None or node.local_alias is None:
            return item
        return items_by_id.get(str(node.local_alias.target_node_id)) or item

    def _node_id_from_mime(self, data: QMimeData) -> str | None:
        if not data.hasFormat(self.MIME_NODE_ID):
            return None
        try:
            node_id = bytes(data.data(self.MIME_NODE_ID)).decode("utf-8").strip()
        except (TypeError, UnicodeDecodeError):
            return None
        return node_id or None

    @staticmethod
    def _build_icons() -> dict[str, QIcon]:
        style = QApplication.style()
        if style is None:
            return {}
        return {
            "project": style.standardIcon(QStyle.StandardPixmap.SP_DriveHDIcon),
            "category": style.standardIcon(QStyle.StandardPixmap.SP_DirClosedIcon),
            "conversation": style.standardIcon(QStyle.StandardPixmap.SP_FileIcon),
            "remote_alias": style.standardIcon(QStyle.StandardPixmap.SP_DriveNetIcon),
            "file": style.standardIcon(QStyle.StandardPixmap.SP_FileIcon),
            "interface": style.standardIcon(QStyle.StandardPixmap.SP_ComputerIcon),
        }
