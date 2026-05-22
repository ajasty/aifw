from __future__ import annotations

import io

from cli.tui_client import (
    InputHistory,
    StdoutActivityPrinter,
    _resolve_send_message_arg,
    alias_aware_browse_workspace,
    format_browse_listing,
    format_message,
    message_display_name,
    normalize_browse_path,
    parse_server_target,
    resolve_alias_aware_conversation,
)


def test_parse_server_target_host_port() -> None:
    target = parse_server_target("localhost:9999")

    assert target.host == "localhost"
    assert target.port == 9999
    assert target.label == "localhost:9999"


def test_parse_server_target_url_uses_default_port() -> None:
    target = parse_server_target("http://example.test", default_port=8765)

    assert target.host == "example.test"
    assert target.port == 8765


def test_normalize_browse_path_accepts_root_and_slashes() -> None:
    assert normalize_browse_path("") == "/"
    assert normalize_browse_path("/Me/Research/Daily") == "Me / Research / Daily"


def test_format_browse_listing_marks_containers_and_conversations() -> None:
    lines = format_browse_listing(
        {
            "requested_path": "/",
            "resolved_path": "/",
            "current_node_type": "root",
            "entries": [
                {
                    "node_type": "category",
                    "title": "Me",
                    "is_container": True,
                    "child_count": 2,
                },
                {
                    "node_type": "conversation",
                    "title": "Daily",
                    "is_container": False,
                    "conversation_id": 42,
                },
            ],
        }
    )

    assert lines[0] == "Listing / [root]"
    assert "category      Me/ (2 children)" in lines[1]
    assert "conversation  Daily (conversation 42)" in lines[2]


def test_message_display_name_uses_participant_metadata() -> None:
    name = message_display_name(
        {
            "role": "user",
            "content_structured_json": {
                "participant_kind": "human",
                "participant_name": "Bill",
            },
        }
    )

    assert name == "Bill"


def test_format_message_indents_multiline_content() -> None:
    text = format_message(
        {
            "id": 1,
            "role": "assistant",
            "agent_name_snapshot": "Helper",
            "content_markdown": "first\nsecond",
            "created_at": "2026-05-21T12:34:56",
            "status": "complete",
        }
    )

    assert text.startswith("12:34 <Helper> first\n")
    assert text.endswith("second")


def test_input_history_cycles_back_and_forward_to_draft() -> None:
    history = InputHistory(max_items=3)
    history.record("!list")
    history.record("!join Me / Daily")

    assert history.previous("dra") == "!join Me / Daily"
    assert history.previous("edited recall") == "!list"
    assert history.next("ignored") == "!join Me / Daily"
    assert history.next("ignored") == "dra"


def test_input_history_records_edited_recall_as_new_entry() -> None:
    history = InputHistory(max_items=3)
    history.record("!join Me / Daily")
    recalled = history.previous("")

    assert recalled == "!join Me / Daily"

    history.record("!join Me / Weekly")

    assert history.previous("") == "!join Me / Weekly"
    assert history.previous("") == "!join Me / Daily"


def test_alias_aware_browse_lists_target_and_overlay_children() -> None:
    workspace = _alias_workspace_payload()

    alias_listing = alias_aware_browse_workspace(workspace, "Me / Alias")
    alias_titles = [entry["title"] for entry in alias_listing["entries"]]
    target_listing = alias_aware_browse_workspace(workspace, "Me / Shared")
    target_titles = [entry["title"] for entry in target_listing["entries"]]

    assert alias_titles == ["Daily", "Only Under Alias"]
    assert target_titles == ["Daily", "Only Under Alias"]


def test_alias_aware_conversation_resolution_follows_alias_path() -> None:
    resolved = resolve_alias_aware_conversation(
        _alias_workspace_payload(),
        conversation_id=None,
        conversation_ref="Me / Alias / Daily",
    )

    assert resolved.conversation_id == 10
    assert resolved.path_label == "Me / Alias / Daily"


def test_alias_aware_conversation_resolution_searches_titles() -> None:
    resolved = resolve_alias_aware_conversation(
        _search_workspace_payload(),
        conversation_id=None,
        conversation_ref="rpi",
    )

    assert resolved.conversation_id == 20
    assert resolved.title == "RPi lab notes"


def test_resolve_send_message_arg_reads_stdin_for_dash(monkeypatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("hello\nfrom stdin\n"))

    assert _resolve_send_message_arg("-") == "hello\nfrom stdin\n"
    assert _resolve_send_message_arg("literal") == "literal"
    assert _resolve_send_message_arg(None) is None


def test_stdout_activity_printer_prints_new_complete_messages_only(capsys) -> None:
    printer = StdoutActivityPrinter(conversation_id=10)
    printer.seed_snapshot(
        {
            "messages": [
                _message(1, "old"),
                _message(2, "working", status="streaming"),
            ]
        }
    )

    printer.emit_snapshot(
        {
            "messages": [
                _message(1, "old"),
                _message(2, "done"),
                _message(3, "new"),
            ]
        }
    )
    printer.emit_snapshot({"messages": [_message(3, "new")]})

    output = capsys.readouterr().out
    assert "old" not in output
    assert output.count("done") == 1
    assert output.count("new") == 1


def _alias_workspace_payload() -> dict[str, object]:
    return {
        "tree_nodes": [
            _node(1, "category", "Me", None),
            _node(2, "category", "Shared", 1),
            _node(3, "conversation", "Daily", 2),
            _node(
                4,
                "category",
                "Alias",
                1,
                local_alias={"target_node_id": 2, "label": "Alias"},
            ),
            _node(5, "category", "Only Under Alias", 4),
        ],
        "conversations_by_tree_node": {
            "3": {"id": 10, "title": "Daily"},
        },
    }


def _search_workspace_payload() -> dict[str, object]:
    return {
        "tree_nodes": [
            _node(1, "category", "Me", None),
            _node(2, "conversation", "RPi lab notes", 1),
            _node(3, "conversation", "Daily", 1),
        ],
        "conversations_by_tree_node": {
            "2": {"id": 20, "title": "RPi lab notes"},
            "3": {"id": 30, "title": "Daily"},
        },
    }


def _message(message_id: int, content: str, *, status: str = "complete") -> dict[str, object]:
    return {
        "id": message_id,
        "conversation_id": 10,
        "role": "user",
        "content_markdown": content,
        "created_at": "2026-05-21T12:34:56",
        "status": status,
        "content_structured_json": {
            "participant_kind": "human",
            "participant_name": "Bill",
        },
    }


def _node(
    node_id: int,
    node_type: str,
    title: str,
    parent_id: int | None,
    *,
    local_alias: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "id": node_id,
        "project_id": 1,
        "parent_id": parent_id,
        "node_type": node_type,
        "title": title,
        "sort_order": node_id,
        "local_alias": local_alias,
        "metadata_json": {},
        "can_have_children": node_type in {"project", "category", "remote_alias"},
    }
