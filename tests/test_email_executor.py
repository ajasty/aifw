from __future__ import annotations

import base64
from email.message import EmailMessage
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from executors.email_executor import (
    EmailExecutorToolRunner,
    _attachment_parts,
    _message_details_payload,
    _select_attachment,
    load_email_executor_config,
)


class EmailExecutorTests(unittest.TestCase):
    def test_load_email_executor_config_reads_example_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "email.yaml"
            config_path.write_text(
                "\n".join(
                    [
                        'imap:',
                        '  host: "imap.example.com"',
                        '  port: 993',
                        '  security: "ssl"',
                        'smtp:',
                        '  host: "smtp.example.com"',
                        '  port: 465',
                        '  security: "ssl"',
                        'auth:',
                        '  username: "me@example.com"',
                        '  password: "secret"',
                        'identity:',
                        '  from_email: "me@example.com"',
                        '  from_name: "Me"',
                        'defaults:',
                        '  mailbox: "INBOX"',
                        '  sent_mailbox: "Sent"',
                    ]
                ),
                encoding="utf-8",
            )

            config = load_email_executor_config(config_path)

            self.assertEqual(config.imap.host, "imap.example.com")
            self.assertEqual(config.smtp.host, "smtp.example.com")
            self.assertEqual(config.auth.username, "me@example.com")
            self.assertEqual(config.identity.from_name, "Me")

    def test_supported_tools_include_mail_operations(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runner = EmailExecutorToolRunner(
                roots=[temp_dir],
                unsafe_full_access=False,
                default_root=Path(temp_dir),
                email_config=load_email_executor_config(
                    _write_email_config(Path(temp_dir) / "email.yaml")
                ),
            )
            self.addCleanup(runner.close)

            tools = runner.supported_tools()

            self.assertIn("check_email_connection", tools)
            self.assertIn("list_email_messages", tools)
            self.assertIn("delete_email_messages", tools)
            self.assertIn("copy_email_messages", tools)
            self.assertIn("move_email_messages", tools)
            self.assertIn("send_email", tools)
            self.assertNotIn("email.list_messages", tools)

    def test_delete_messages_marks_deleted_and_expunge(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runner = EmailExecutorToolRunner(
                roots=[temp_dir],
                unsafe_full_access=False,
                default_root=Path(temp_dir),
                email_config=load_email_executor_config(
                    _write_email_config(Path(temp_dir) / "email.yaml")
                ),
            )
            self.addCleanup(runner.close)
            client = _FakeImapClient()

            with patch("executors.email_executor._imap_connection", return_value=_FakeImapConnection(client)):
                result = runner.execute(
                    "delete_email_messages",
                    {"mailbox": "INBOX", "uids": ["101", "102"]},
                )

            self.assertEqual(client.selected_mailboxes, [("INBOX", False)])
            self.assertEqual(client.uid_calls, [("store", "101,102", "+FLAGS.SILENT", "(\\Deleted)")])
            self.assertEqual(client.expunge_calls, 1)
            self.assertEqual(result["deleted_count"], 2)
            self.assertTrue(result["expunged"])

    def test_copy_messages_issues_uid_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runner = EmailExecutorToolRunner(
                roots=[temp_dir],
                unsafe_full_access=False,
                default_root=Path(temp_dir),
                email_config=load_email_executor_config(
                    _write_email_config(Path(temp_dir) / "email.yaml")
                ),
            )
            self.addCleanup(runner.close)
            client = _FakeImapClient()

            with patch("executors.email_executor._imap_connection", return_value=_FakeImapConnection(client)):
                result = runner.execute(
                    "copy_email_messages",
                    {
                        "source_mailbox": "INBOX",
                        "destination_mailbox": "Archive",
                        "uid": "700",
                    },
                )

            self.assertEqual(client.selected_mailboxes, [("INBOX", False)])
            self.assertEqual(client.uid_calls, [("copy", "700", "Archive")])
            self.assertEqual(client.expunge_calls, 0)
            self.assertEqual(result["copied_count"], 1)

    def test_move_messages_copies_then_deletes_then_expunge(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runner = EmailExecutorToolRunner(
                roots=[temp_dir],
                unsafe_full_access=False,
                default_root=Path(temp_dir),
                email_config=load_email_executor_config(
                    _write_email_config(Path(temp_dir) / "email.yaml")
                ),
            )
            self.addCleanup(runner.close)
            client = _FakeImapClient()

            with patch("executors.email_executor._imap_connection", return_value=_FakeImapConnection(client)):
                result = runner.execute(
                    "move_email_messages",
                    {
                        "source_mailbox": "INBOX",
                        "destination_mailbox": "Archive",
                        "uids": "801,802",
                    },
                )

            self.assertEqual(client.selected_mailboxes, [("INBOX", False)])
            self.assertEqual(
                client.uid_calls,
                [
                    ("copy", "801,802", "Archive"),
                    ("store", "801,802", "+FLAGS.SILENT", "(\\Deleted)"),
                ],
            )
            self.assertEqual(client.expunge_calls, 1)
            self.assertEqual(result["moved_count"], 2)
            self.assertEqual(result["destination_mailbox"], "Archive")

    def test_message_details_payload_extracts_bodies_and_attachments(self) -> None:
        message = EmailMessage()
        message["Subject"] = "Hello"
        message["From"] = "sender@example.com"
        message["To"] = "recipient@example.com"
        message.set_content("Plain body")
        message.add_alternative("<p>HTML body</p>", subtype="html")
        message.add_attachment(
            b"notes",
            maintype="text",
            subtype="plain",
            filename="notes.txt",
        )

        result = _message_details_payload(message, uid="123", mailbox="INBOX", body_limit_chars=20000)

        self.assertEqual(result["subject"], "Hello")
        self.assertIn("Plain body", result["body_text"])
        self.assertIn("HTML body", result["body_html"])
        self.assertEqual(result["attachments"][0]["filename"], "notes.txt")

    def test_select_attachment_by_filename(self) -> None:
        message = EmailMessage()
        message.set_content("Body")
        message.add_attachment(
            base64.b64decode("SGVsbG8="),
            maintype="application",
            subtype="octet-stream",
            filename="hello.bin",
        )

        attachment = _select_attachment(
            _attachment_parts(message),
            attachment_index=None,
            attachment_filename="hello.bin",
        )

        self.assertEqual(attachment.get_filename(), "hello.bin")


class _FakeImapConnection:
    def __init__(self, client: "_FakeImapClient") -> None:
        self._client = client

    def __enter__(self) -> "_FakeImapClient":
        return self._client

    def __exit__(self, exc_type, exc, tb) -> None:
        del exc_type, exc, tb


class _FakeImapClient:
    def __init__(self) -> None:
        self.selected_mailboxes: list[tuple[str, bool]] = []
        self.uid_calls: list[tuple[str, ...]] = []
        self.expunge_calls = 0

    def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
        self.selected_mailboxes.append((mailbox, readonly))
        return "OK", [b"selected"]

    def uid(self, command: str, *args: str) -> tuple[str, list[bytes]]:
        self.uid_calls.append((command, *args))
        return "OK", [b"ok"]

    def expunge(self) -> tuple[str, list[bytes]]:
        self.expunge_calls += 1
        return "OK", [b"expunged"]


def _write_email_config(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                'imap:',
                '  host: "imap.example.com"',
                '  port: 993',
                '  security: "ssl"',
                'smtp:',
                '  host: "smtp.example.com"',
                '  port: 465',
                '  security: "ssl"',
                'auth:',
                '  username: "me@example.com"',
                '  password: "secret"',
                'identity:',
                '  from_email: "me@example.com"',
                'defaults:',
                '  mailbox: "INBOX"',
            ]
        ),
        encoding="utf-8",
    )
    return path


if __name__ == "__main__":
    unittest.main()
