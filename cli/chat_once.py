from __future__ import annotations

import argparse
from dataclasses import dataclass
import signal
import sys
import threading
import time
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

try:
    from lib.runtime_config import BACKEND_DEFAULT_HOST, BACKEND_DEFAULT_PORT
except ModuleNotFoundError:
    BACKEND_DEFAULT_HOST = "127.0.0.1"
    BACKEND_DEFAULT_PORT = 8765

from lib.conversation_locator import resolve_conversation
from backend.config import load_workspace_backend_config
from lib.workspace_transport.headless import ExecutorJSONConnection


@dataclass(slots=True)
class _AssistantMessageState:
    emitted_text: str
    status: str


def main(argv: list[str] | None = None) -> int:
    argv_list = list(argv) if argv is not None else sys.argv[1:]
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config", type=Path, default=None)
    pre_args, _ = pre_parser.parse_known_args(argv_list)
    loaded_config = load_workspace_backend_config(pre_args.config) if pre_args.config is not None else load_workspace_backend_config()

    parser = argparse.ArgumentParser(
        description="Send one message to a running conversation and print the active agent response",
    )
    parser.add_argument("conversation", nargs="?", help="Conversation title or full workspace path")
    parser.add_argument("--conversation-id", type=int, default=None, help="Target a conversation by numeric ID")
    parser.add_argument("--message", help="Message text to send; if omitted, stdin is read")
    parser.add_argument("--config", type=Path, default=pre_args.config, help="Optional YAML config path")
    parser.add_argument("--host", default=loaded_config.server.host or BACKEND_DEFAULT_HOST, help=f"Backend host, default {loaded_config.server.host or BACKEND_DEFAULT_HOST}")
    parser.add_argument("--port", type=int, default=loaded_config.server.port or BACKEND_DEFAULT_PORT, help=f"Backend port, default {loaded_config.server.port or BACKEND_DEFAULT_PORT}")
    parser.add_argument("--follow", action="store_true", help="Keep monitoring the conversation until interrupted")
    parser.add_argument("--verbose", action="store_true", help="Print conversation/stream status details to stderr")
    args = parser.parse_args(argv_list)

    if args.conversation_id is None and not (args.conversation or "").strip():
        parser.error("Provide either a positional conversation name/path or --conversation-id.")

    message_text = _resolve_message_text(args.message)
    if not message_text:
        parser.error("Provide --message or pipe a non-empty message on stdin.")

    connection = ExecutorJSONConnection(host=str(args.host), port=int(args.port))
    stop_requested = threading.Event()
    active_stream_id: str | None = None
    exit_code = 0
    previous_sigterm_handler = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(signum, frame) -> None:
        del signum, frame
        if stop_requested.is_set():
            return
        stop_requested.set()
        _request_stop(connection, active_stream_id)

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        connection.connect()
        workspace = connection.request("workspace.load")
        resolved = resolve_conversation(
            workspace,
            conversation_id=args.conversation_id,
            conversation_ref=args.conversation,
        )
        prepared = connection.request(
            "chat.send",
            {
                "conversation_id": resolved.conversation_id,
                "text": message_text,
            },
            timeout=30.0,
        )
        active_stream_id = str(prepared.get("stream_id") or "").strip() or None
        if active_stream_id is None:
            raise RuntimeError("Backend did not return a stream_id.")
        effective_config = prepared.get("effective_config")
        active_agent_name = ""
        if isinstance(effective_config, dict):
            active_agent_name = str(effective_config.get("active_agent_name") or "").strip()
        if args.verbose:
            agent_label = active_agent_name or "active agent"
            _print_status(
                f"Sending to conversation {resolved.conversation_id}: {resolved.path_label} "
                f"(responding agent: {agent_label})",
            )

        exit_code = _wait_for_stream(
            connection,
            stream_id=active_stream_id,
            stop_requested=stop_requested,
            verbose=bool(args.verbose),
        )
        active_stream_id = None
        if exit_code == 0 and args.follow and not stop_requested.is_set():
            _monitor_conversation(
                connection,
                conversation_id=resolved.conversation_id,
                stop_requested=stop_requested,
                verbose=bool(args.verbose),
            )
            exit_code = 130 if stop_requested.is_set() else 0
    except KeyboardInterrupt:
        stop_requested.set()
        _request_stop(connection, active_stream_id)
        try:
            if active_stream_id:
                exit_code = _wait_for_stream(
                    connection,
                    stream_id=active_stream_id,
                    stop_requested=stop_requested,
                    verbose=bool(args.verbose),
                )
            else:
                exit_code = 130
        except Exception:
            exit_code = 130
    except Exception as exc:
        print(str(exc), file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        connection.close()
        signal.signal(signal.SIGTERM, previous_sigterm_handler)
    return exit_code


def _resolve_message_text(explicit_message: str | None) -> str:
    if explicit_message is not None:
        return explicit_message.strip()
    if sys.stdin.isatty():
        return ""
    return sys.stdin.read().strip()


def _wait_for_stream(
    connection: ExecutorJSONConnection,
    *,
    stream_id: str,
    stop_requested: threading.Event,
    verbose: bool,
) -> int:
    printed_text = ""
    current_phase = ""
    while True:
        event = connection.next_event(timeout=1.0)
        if event is None:
            continue
        if event.event == "connection.closed":
            raise RuntimeError("Backend connection closed.")
        if not isinstance(event.data, dict):
            continue
        payload = event.data
        payload_stream_id = str(payload.get("stream_id") or "").strip()
        if payload_stream_id != stream_id:
            continue

        if event.event == "chat.started":
            if verbose:
                phase = str(payload.get("phase") or "starting").strip() or "starting"
                current_phase = phase
                _print_status(f"Stream started ({phase})")
            continue

        if event.event == "chat.progress":
            phase = str(payload.get("phase") or "").strip()
            if verbose and phase and phase != current_phase:
                current_phase = phase
                _print_status(f"Phase: {phase}")
            continue

        if event.event == "chat.delta":
            delta = str(payload.get("delta") or "")
            if not delta:
                message = payload.get("message")
                if isinstance(message, dict):
                    full_text = _message_text(message)
                    delta = _missing_text(full_text, printed_text)
            if delta:
                sys.stdout.write(delta)
                sys.stdout.flush()
                printed_text += delta
            continue

        if event.event == "chat.completed":
            message = payload.get("message")
            if isinstance(message, dict):
                full_text = _message_text(message)
                tail = _missing_text(full_text, printed_text)
                if tail:
                    sys.stdout.write(tail)
                    printed_text += tail
            if printed_text and not printed_text.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
            return 0

        if event.event == "chat.cancelled":
            message = payload.get("message")
            if isinstance(message, dict):
                full_text = _message_text(message)
                tail = _missing_text(full_text, printed_text)
                if tail:
                    sys.stdout.write(tail)
                    printed_text += tail
            if printed_text and not printed_text.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
            if verbose:
                _print_status("Stream cancelled")
            return 130 if stop_requested.is_set() else 1

        if event.event == "chat.failed":
            message = payload.get("message")
            if isinstance(message, dict):
                full_text = _message_text(message)
                tail = _missing_text(full_text, printed_text)
                if tail:
                    sys.stdout.write(tail)
                    printed_text += tail
            if printed_text and not printed_text.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
            error_text = str(payload.get("error") or "The chat request failed.")
            print(error_text, file=sys.stderr, flush=True)
            return 1


def _message_text(message_payload: dict[str, object]) -> str:
    return str(message_payload.get("content_markdown") or "")


def _missing_text(full_text: str, emitted_text: str) -> str:
    if not emitted_text:
        return full_text
    if full_text.startswith(emitted_text):
        return full_text[len(emitted_text):]
    return full_text if full_text != emitted_text else ""


def _request_stop(connection: ExecutorJSONConnection, stream_id: str | None) -> None:
    if not stream_id or not connection.is_connected:
        return
    try:
        connection.request("chat.stop", {"stream_id": stream_id}, timeout=5.0)
    except Exception:
        pass


def _print_status(text: str) -> None:
    timestamp = time.strftime("%H:%M:%S")
    print(f"[{timestamp}] {text}", file=sys.stderr, flush=True)


def _monitor_conversation(
    connection: ExecutorJSONConnection,
    *,
    conversation_id: int,
    stop_requested: threading.Event,
    verbose: bool,
) -> None:
    snapshot = connection.request("conversation.get_snapshot", {"conversation_id": conversation_id}, timeout=30.0)
    state_token = str(snapshot.get("state_token") or "")
    known_assistant_messages = _assistant_message_states(snapshot)
    if verbose:
        _print_status("Monitoring conversation. Press Ctrl-C to stop.")

    last_token_check = time.monotonic()
    while not stop_requested.is_set():
        event = connection.next_event(timeout=1.0)
        should_refresh = False
        if event is not None:
            if event.event == "connection.closed":
                raise RuntimeError("Backend connection closed.")
            if isinstance(event.data, dict) and _event_affects_conversation(event.event, event.data, conversation_id):
                should_refresh = True

        now = time.monotonic()
        if not should_refresh and (now - last_token_check) >= 3.0:
            token_payload = connection.request(
                "conversation.get_state_token",
                {"conversation_id": conversation_id},
                timeout=10.0,
            )
            latest_token = str(token_payload.get("token") or "")
            last_token_check = now
            if latest_token and latest_token != state_token:
                should_refresh = True

        if not should_refresh:
            continue

        snapshot = connection.request("conversation.get_snapshot", {"conversation_id": conversation_id}, timeout=30.0)
        state_token = str(snapshot.get("state_token") or state_token)
        _emit_new_assistant_output(snapshot, known_assistant_messages, verbose=verbose)
        last_token_check = time.monotonic()


def _assistant_message_states(snapshot_payload: dict[str, object]) -> dict[int, _AssistantMessageState]:
    states: dict[int, _AssistantMessageState] = {}
    for message in snapshot_payload.get("messages", []):
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "") != "assistant":
            continue
        message_id = int(message.get("id"))
        states[message_id] = _AssistantMessageState(
            emitted_text=str(message.get("content_markdown") or ""),
            status=str(message.get("status") or ""),
        )
    return states


def _event_affects_conversation(event_name: str, payload: dict[str, object], conversation_id: int) -> bool:
    event_conversation_id = payload.get("conversation_id")
    if event_conversation_id is not None and int(event_conversation_id) == conversation_id:
        return True
    if event_name != "workspace.changed":
        return False
    reason = str(payload.get("reason") or "").strip()
    affected_ids = payload.get("conversation_ids")
    if isinstance(affected_ids, list):
        return conversation_id in {int(item) for item in affected_ids if item is not None}
    if reason in {"executor_registered", "executor_unregistered"}:
        return True
    return False


def _emit_new_assistant_output(
    snapshot_payload: dict[str, object],
    known_assistant_messages: dict[int, _AssistantMessageState],
    *,
    verbose: bool,
) -> None:
    for message in snapshot_payload.get("messages", []):
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "") != "assistant":
            continue
        message_id = int(message.get("id"))
        full_text = str(message.get("content_markdown") or "")
        status = str(message.get("status") or "")
        previous = known_assistant_messages.get(message_id)
        previous_text = previous.emitted_text if previous is not None else ""
        if previous is None and verbose:
            agent_name = str(message.get("agent_name_snapshot") or "").strip()
            if agent_name:
                _print_status(f"Assistant reply started: {agent_name}")
        tail = _missing_text(full_text, previous_text)
        if tail:
            if previous is None and previous_text == "" and not full_text.startswith(previous_text):
                sys.stdout.write(full_text)
            else:
                sys.stdout.write(tail)
            sys.stdout.flush()
        if status in {"complete", "error"} and full_text and not full_text.endswith("\n"):
            if previous is None or previous.status != status:
                sys.stdout.write("\n")
                sys.stdout.flush()
        known_assistant_messages[message_id] = _AssistantMessageState(emitted_text=full_text, status=status)


if __name__ == "__main__":
    raise SystemExit(main())
