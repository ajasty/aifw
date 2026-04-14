from __future__ import annotations

import base64
from email.message import EmailMessage
from pathlib import Path
import tempfile
import unittest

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

            self.assertIn("email.check_connection", tools)
            self.assertIn("email.list_messages", tools)
            self.assertIn("email.write_message", tools)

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
