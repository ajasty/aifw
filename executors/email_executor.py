from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import formataddr, make_msgid
import imaplib
import mimetypes
from pathlib import Path
import smtplib
import ssl
import sys
import time
from typing import Any, Callable

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from executors.executor import BaseExecutorApp, BaseExecutorToolRunner
from executors.tool_support import (
    EMAIL_TOOL_DEFINITIONS,
    EMAIL_TOOL_NAMES,
    GPT_EXECUTOR_TOOL_ALIASES,
    canonical_executor_tool_name,
)
from workspace_backend_config import _as_bool, _as_int, _as_mapping, _as_text, _load_yaml_mapping


@dataclass(slots=True)
class EmailServerConfig:
    host: str = ""
    port: int = 0
    security: str = "ssl"


@dataclass(slots=True)
class EmailAuthConfig:
    username: str = ""
    password: str = ""


@dataclass(slots=True)
class EmailIdentityConfig:
    from_email: str = ""
    from_name: str = ""
    reply_to: str = ""


@dataclass(slots=True)
class EmailDefaultsConfig:
    mailbox: str = "INBOX"
    sent_mailbox: str = "Sent"
    list_limit: int = 25
    body_limit_chars: int = 20000
    attachment_limit_bytes: int = 65536
    save_sent_copy: bool = True


@dataclass(slots=True)
class EmailExecutorConfig:
    imap: EmailServerConfig = field(default_factory=EmailServerConfig)
    smtp: EmailServerConfig = field(default_factory=EmailServerConfig)
    auth: EmailAuthConfig = field(default_factory=EmailAuthConfig)
    identity: EmailIdentityConfig = field(default_factory=EmailIdentityConfig)
    defaults: EmailDefaultsConfig = field(default_factory=EmailDefaultsConfig)


class EmailExecutorToolRunner(BaseExecutorToolRunner):
    def __init__(
        self,
        *,
        roots: list[str],
        unsafe_full_access: bool,
        default_root: Path | None,
        email_config: EmailExecutorConfig,
    ) -> None:
        super().__init__(roots=roots, unsafe_full_access=unsafe_full_access, default_root=default_root)
        self._email_config = email_config

    def supported_tools(self) -> list[str]:
        return [GPT_EXECUTOR_TOOL_ALIASES[name] for name in EMAIL_TOOL_NAMES]

    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del request_context
        tool_name = canonical_executor_tool_name(tool_name)
        if tool_name == "email.check_connection":
            return self._check_connection()
        if tool_name == "email.list_mailboxes":
            return self._list_mailboxes()
        if tool_name == "email.list_messages":
            return self._list_messages(arguments)
        if tool_name == "email.read_message":
            return self._read_message(arguments)
        if tool_name == "email.read_attachment":
            return self._read_attachment(arguments)
        if tool_name == "email.delete_messages":
            return self._delete_messages(arguments)
        if tool_name == "email.copy_messages":
            return self._copy_messages(arguments)
        if tool_name == "email.move_messages":
            return self._move_messages(arguments)
        if tool_name == "email.write_message":
            return self._write_message(arguments)
        if tool_name == "email.create_mailbox":
            return self._create_mailbox(arguments)
        if tool_name == "email.rename_mailbox":
            return self._rename_mailbox(arguments)
        if tool_name == "email.delete_mailbox":
            return self._delete_mailbox(arguments)
        raise RuntimeError(f"Unsupported tool: {tool_name}")

    def _check_connection(self) -> dict[str, Any]:
        imap_capabilities: list[str] = []
        smtp_features: list[str] = []
        with _imap_connection(self._email_config) as client:
            imap_capabilities = sorted(_decode_capability(item) for item in getattr(client, "capabilities", ()) if item)
        with _smtp_connection(self._email_config) as client:
            smtp_features = sorted(str(item) for item in getattr(client, "esmtp_features", {}).keys())
        return {
            "account": self._email_config.auth.username,
            "from_email": self._email_config.identity.from_email,
            "default_mailbox": self._email_config.defaults.mailbox,
            "sent_mailbox": self._email_config.defaults.sent_mailbox,
            "imap_connected": True,
            "smtp_connected": True,
            "imap_capabilities": imap_capabilities,
            "smtp_features": smtp_features,
        }

    def _list_mailboxes(self) -> dict[str, Any]:
        with _imap_connection(self._email_config) as client:
            status, payload = client.list()
            if status != "OK":
                raise RuntimeError("IMAP LIST failed.")
            mailboxes = [_parse_mailbox_list_entry(item) for item in payload or [] if item]
        return {"mailboxes": mailboxes}

    def _list_messages(self, arguments: dict[str, Any]) -> dict[str, Any]:
        mailbox = _mailbox_name(arguments.get("mailbox"), default=self._email_config.defaults.mailbox)
        limit = _bounded_int(arguments.get("limit"), default=self._email_config.defaults.list_limit, minimum=1, maximum=200)
        search = str(arguments.get("search") or "ALL").strip() or "ALL"
        with _imap_connection(self._email_config) as client:
            _select_mailbox(client, mailbox)
            status, payload = client.uid("search", None, search)
            if status != "OK":
                raise RuntimeError(f"IMAP search failed for mailbox {mailbox}.")
            uid_bytes = [item for item in (payload[0].split() if payload and payload[0] else []) if item]
            uids = [item.decode("ascii", errors="replace") for item in reversed(uid_bytes[-limit:])]
            messages = [_fetch_message_summary(client, uid) for uid in uids]
        return {
            "mailbox": mailbox,
            "search": search,
            "limit": limit,
            "messages": messages,
        }

    def _read_message(self, arguments: dict[str, Any]) -> dict[str, Any]:
        mailbox = _mailbox_name(arguments.get("mailbox"), default=self._email_config.defaults.mailbox)
        uid = _required_text(arguments.get("uid"), name="uid")
        body_limit_chars = _bounded_int(
            arguments.get("body_limit_chars"),
            default=self._email_config.defaults.body_limit_chars,
            minimum=256,
            maximum=200000,
        )
        with _imap_connection(self._email_config) as client:
            _select_mailbox(client, mailbox)
            message_bytes = _fetch_full_message_bytes(client, uid)
        parsed = BytesParser(policy=policy.default).parsebytes(message_bytes)
        return _message_details_payload(
            parsed,
            uid=uid,
            mailbox=mailbox,
            body_limit_chars=body_limit_chars,
        )

    def _read_attachment(self, arguments: dict[str, Any]) -> dict[str, Any]:
        mailbox = _mailbox_name(arguments.get("mailbox"), default=self._email_config.defaults.mailbox)
        uid = _required_text(arguments.get("uid"), name="uid")
        attachment_index = _optional_int(arguments.get("attachment_index"))
        attachment_filename = _optional_text(arguments.get("attachment_filename"))
        decode_text = bool(arguments.get("decode_text", True))
        max_bytes = _bounded_int(
            arguments.get("max_bytes"),
            default=self._email_config.defaults.attachment_limit_bytes,
            minimum=256,
            maximum=2 * 1024 * 1024,
        )
        with _imap_connection(self._email_config) as client:
            _select_mailbox(client, mailbox)
            message_bytes = _fetch_full_message_bytes(client, uid)
        parsed = BytesParser(policy=policy.default).parsebytes(message_bytes)
        attachments = _attachment_parts(parsed)
        attachment = _select_attachment(
            attachments,
            attachment_index=attachment_index,
            attachment_filename=attachment_filename,
        )
        content_bytes = attachment.get_payload(decode=True) or b""
        truncated = len(content_bytes) > max_bytes
        returned_bytes = content_bytes[:max_bytes]
        content_type = str(attachment.get_content_type() or "application/octet-stream")
        charset = str(attachment.get_content_charset() or "utf-8")
        result = {
            "mailbox": mailbox,
            "uid": uid,
            "attachment_index": attachments.index(attachment),
            "filename": attachment.get_filename() or "",
            "content_type": content_type,
            "size": len(content_bytes),
            "bytes_returned": len(returned_bytes),
            "truncated": truncated,
        }
        if decode_text and content_type.startswith("text/"):
            result["text_content"] = returned_bytes.decode(charset, errors="replace")
            result["encoding"] = charset
        else:
            result["content_base64"] = base64.b64encode(returned_bytes).decode("ascii")
            result["encoding"] = "base64"
        return result

    def _delete_messages(self, arguments: dict[str, Any]) -> dict[str, Any]:
        mailbox = _mailbox_name(arguments.get("mailbox"), default=self._email_config.defaults.mailbox)
        uids = _message_uid_list(arguments)
        expunge = _as_bool(arguments.get("expunge"), default=True)
        with _imap_connection(self._email_config) as client:
            _select_mailbox(client, mailbox, readonly=False)
            _mark_messages_deleted(client, uids)
            if expunge:
                _expunge_mailbox(client, mailbox)
        return {
            "mailbox": mailbox,
            "uids": uids,
            "deleted_count": len(uids),
            "expunged": expunge,
        }

    def _copy_messages(self, arguments: dict[str, Any]) -> dict[str, Any]:
        source_mailbox = _mailbox_name(arguments.get("source_mailbox"), default=self._email_config.defaults.mailbox)
        destination_mailbox = _required_text(arguments.get("destination_mailbox"), name="destination_mailbox")
        uids = _message_uid_list(arguments)
        with _imap_connection(self._email_config) as client:
            _select_mailbox(client, source_mailbox, readonly=False)
            _copy_messages_to_mailbox(client, uids, destination_mailbox)
        return {
            "source_mailbox": source_mailbox,
            "destination_mailbox": destination_mailbox,
            "uids": uids,
            "copied_count": len(uids),
        }

    def _move_messages(self, arguments: dict[str, Any]) -> dict[str, Any]:
        source_mailbox = _mailbox_name(arguments.get("source_mailbox"), default=self._email_config.defaults.mailbox)
        destination_mailbox = _required_text(arguments.get("destination_mailbox"), name="destination_mailbox")
        if source_mailbox == destination_mailbox:
            raise RuntimeError("move_email_messages requires destination_mailbox to differ from source_mailbox.")
        uids = _message_uid_list(arguments)
        with _imap_connection(self._email_config) as client:
            _select_mailbox(client, source_mailbox, readonly=False)
            _copy_messages_to_mailbox(client, uids, destination_mailbox)
            _mark_messages_deleted(client, uids)
            _expunge_mailbox(client, source_mailbox)
        return {
            "source_mailbox": source_mailbox,
            "destination_mailbox": destination_mailbox,
            "uids": uids,
            "moved_count": len(uids),
            "expunged": True,
        }

    def _write_message(self, arguments: dict[str, Any]) -> dict[str, Any]:
        to_addrs = _address_list(arguments.get("to"))
        cc_addrs = _address_list(arguments.get("cc"))
        bcc_addrs = _address_list(arguments.get("bcc"))
        recipients = to_addrs + cc_addrs + bcc_addrs
        if not recipients:
            raise RuntimeError("send_email requires at least one recipient in to, cc, or bcc.")
        subject = _required_text(arguments.get("subject"), name="subject")
        text_body = _optional_text(arguments.get("text_body")) or ""
        html_body = _optional_text(arguments.get("html_body")) or ""
        if not text_body and not html_body:
            raise RuntimeError("send_email requires text_body or html_body.")
        message = EmailMessage()
        from_email = _required_text(
            _optional_text(arguments.get("from_email")) or self._email_config.identity.from_email,
            name="from_email",
        )
        from_name = _optional_text(arguments.get("from_name")) or self._email_config.identity.from_name
        message["From"] = formataddr((from_name, from_email)) if from_name else from_email
        if to_addrs:
            message["To"] = ", ".join(to_addrs)
        if cc_addrs:
            message["Cc"] = ", ".join(cc_addrs)
        if self._email_config.identity.reply_to:
            message["Reply-To"] = self._email_config.identity.reply_to
        message["Subject"] = subject
        message["Message-ID"] = make_msgid()
        if text_body:
            message.set_content(text_body)
        else:
            message.set_content("This message contains HTML content.", subtype="plain")
        if html_body:
            message.add_alternative(html_body, subtype="html")
        for attachment in _attachment_payloads(arguments.get("attachments")):
            data = base64.b64decode(attachment["content_base64"].encode("ascii"), validate=True)
            content_type = attachment["content_type"] or mimetypes.guess_type(attachment["filename"])[0] or "application/octet-stream"
            maintype, subtype = content_type.split("/", 1)
            message.add_attachment(
                data,
                maintype=maintype,
                subtype=subtype,
                filename=attachment["filename"],
            )

        with _smtp_connection(self._email_config) as client:
            client.send_message(message, from_addr=from_email, to_addrs=recipients)

        saved_to_sent = False
        save_copy = bool(arguments.get("save_copy", self._email_config.defaults.save_sent_copy))
        if save_copy and self._email_config.defaults.sent_mailbox:
            try:
                with _imap_connection(self._email_config) as client:
                    client.append(
                        self._email_config.defaults.sent_mailbox,
                        "\\Seen",
                        imaplib.Time2Internaldate(time.time()),
                        message.as_bytes(policy=policy.SMTP),
                    )
                saved_to_sent = True
            except Exception:
                saved_to_sent = False

        return {
            "sent": True,
            "message_id": str(message.get("Message-ID") or ""),
            "subject": subject,
            "to": to_addrs,
            "cc": cc_addrs,
            "bcc_count": len(bcc_addrs),
            "saved_to_sent": saved_to_sent,
        }

    def _create_mailbox(self, arguments: dict[str, Any]) -> dict[str, Any]:
        mailbox = _required_text(arguments.get("mailbox"), name="mailbox")
        with _imap_connection(self._email_config) as client:
            status, payload = client.create(mailbox)
            if status != "OK":
                raise RuntimeError(_imap_error_text(payload, default=f"Failed to create mailbox {mailbox}."))
        return {"mailbox": mailbox, "created": True}

    def _rename_mailbox(self, arguments: dict[str, Any]) -> dict[str, Any]:
        old_mailbox = _required_text(arguments.get("old_mailbox"), name="old_mailbox")
        new_mailbox = _required_text(arguments.get("new_mailbox"), name="new_mailbox")
        with _imap_connection(self._email_config) as client:
            status, payload = client.rename(old_mailbox, new_mailbox)
            if status != "OK":
                raise RuntimeError(_imap_error_text(payload, default=f"Failed to rename mailbox {old_mailbox}."))
        return {"old_mailbox": old_mailbox, "new_mailbox": new_mailbox, "renamed": True}

    def _delete_mailbox(self, arguments: dict[str, Any]) -> dict[str, Any]:
        mailbox = _required_text(arguments.get("mailbox"), name="mailbox")
        with _imap_connection(self._email_config) as client:
            status, payload = client.delete(mailbox)
            if status != "OK":
                raise RuntimeError(_imap_error_text(payload, default=f"Failed to delete mailbox {mailbox}."))
        return {"mailbox": mailbox, "deleted": True}


class EmailExecutorApp(BaseExecutorApp):
    description = "Headless email executor client for remote mail tools"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--email-config",
            type=Path,
            required=True,
            help="YAML config file with IMAP/SMTP host and login information.",
        )

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> EmailExecutorToolRunner:
        return EmailExecutorToolRunner(
            roots=roots,
            unsafe_full_access=bool(args.unsafe_full_access),
            default_root=default_root,
            email_config=load_email_executor_config(Path(args.email_config)),
        )


def load_email_executor_config(path: Path) -> EmailExecutorConfig:
    payload = _load_yaml_mapping(path)
    imap_payload = _as_mapping(payload.get("imap"))
    smtp_payload = _as_mapping(payload.get("smtp"))
    auth_payload = _as_mapping(payload.get("auth"))
    identity_payload = _as_mapping(payload.get("identity"))
    defaults_payload = _as_mapping(payload.get("defaults"))
    config = EmailExecutorConfig(
        imap=EmailServerConfig(
            host=_as_text(imap_payload.get("host"), ""),
            port=_as_int(imap_payload.get("port"), 993),
            security=_normalize_mail_security(imap_payload.get("security"), default="ssl"),
        ),
        smtp=EmailServerConfig(
            host=_as_text(smtp_payload.get("host"), ""),
            port=_as_int(smtp_payload.get("port"), 465),
            security=_normalize_mail_security(smtp_payload.get("security"), default="ssl"),
        ),
        auth=EmailAuthConfig(
            username=_as_text(auth_payload.get("username"), ""),
            password=_as_text(auth_payload.get("password"), ""),
        ),
        identity=EmailIdentityConfig(
            from_email=_as_text(identity_payload.get("from_email"), _as_text(auth_payload.get("username"), "")),
            from_name=_as_text(identity_payload.get("from_name"), ""),
            reply_to=_as_text(identity_payload.get("reply_to"), ""),
        ),
        defaults=EmailDefaultsConfig(
            mailbox=_as_text(defaults_payload.get("mailbox"), "INBOX"),
            sent_mailbox=_as_text(defaults_payload.get("sent_mailbox"), "Sent"),
            list_limit=_as_int(defaults_payload.get("list_limit"), 25),
            body_limit_chars=_as_int(defaults_payload.get("body_limit_chars"), 20000),
            attachment_limit_bytes=_as_int(defaults_payload.get("attachment_limit_bytes"), 65536),
            save_sent_copy=_as_bool(defaults_payload.get("save_sent_copy"), default=True),
        ),
    )
    _validate_email_executor_config(config, path=path)
    return config


def _validate_email_executor_config(config: EmailExecutorConfig, *, path: Path) -> None:
    missing: list[str] = []
    if not config.imap.host:
        missing.append("imap.host")
    if not config.smtp.host:
        missing.append("smtp.host")
    if not config.auth.username:
        missing.append("auth.username")
    if not config.auth.password:
        missing.append("auth.password")
    if not config.identity.from_email:
        missing.append("identity.from_email")
    if missing:
        raise RuntimeError(f"Email executor config {path} is missing required fields: {', '.join(missing)}")


def _normalize_mail_security(value: object, *, default: str) -> str:
    normalized = str(value or default).strip().lower() or default
    if normalized not in {"ssl", "starttls", "plain"}:
        raise RuntimeError(f"Unsupported mail security mode '{normalized}'. Use ssl, starttls, or plain.")
    return normalized


def _imap_connection(config: EmailExecutorConfig):
    client = None
    try:
        if config.imap.security == "ssl":
            client = imaplib.IMAP4_SSL(config.imap.host, config.imap.port)
        else:
            client = imaplib.IMAP4(config.imap.host, config.imap.port)
            if config.imap.security == "starttls":
                client.starttls(ssl_context=ssl.create_default_context())
        client.login(config.auth.username, config.auth.password)
        return _CloseableImapConnection(client)
    except Exception:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass
        raise


class _CloseableImapConnection:
    def __init__(self, client: imaplib.IMAP4) -> None:
        self.client = client

    def __enter__(self) -> imaplib.IMAP4:
        return self.client

    def __exit__(self, exc_type, exc, tb) -> None:
        del exc_type, exc, tb
        try:
            self.client.logout()
        except Exception:
            pass


def _smtp_connection(config: EmailExecutorConfig):
    client: smtplib.SMTP | smtplib.SMTP_SSL | None = None
    try:
        if config.smtp.security == "ssl":
            client = smtplib.SMTP_SSL(config.smtp.host, config.smtp.port, timeout=30)
        else:
            client = smtplib.SMTP(config.smtp.host, config.smtp.port, timeout=30)
            client.ehlo()
            if config.smtp.security == "starttls":
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
        client.login(config.auth.username, config.auth.password)
        return _CloseableSmtpConnection(client)
    except Exception:
        if client is not None:
            try:
                client.quit()
            except Exception:
                try:
                    client.close()
                except Exception:
                    pass
        raise


class _CloseableSmtpConnection:
    def __init__(self, client: smtplib.SMTP | smtplib.SMTP_SSL) -> None:
        self.client = client

    def __enter__(self) -> smtplib.SMTP | smtplib.SMTP_SSL:
        return self.client

    def __exit__(self, exc_type, exc, tb) -> None:
        del exc_type, exc, tb
        try:
            self.client.quit()
        except Exception:
            try:
                self.client.close()
            except Exception:
                pass


def _select_mailbox(client: imaplib.IMAP4, mailbox: str, *, readonly: bool = True) -> None:
    status, payload = client.select(mailbox, readonly=readonly)
    if status != "OK":
        raise RuntimeError(_imap_error_text(payload, default=f"Failed to select mailbox {mailbox}."))


def _mark_messages_deleted(client: imaplib.IMAP4, uids: list[str]) -> None:
    uid_set = _uid_set(uids)
    status, payload = client.uid("store", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
    if status != "OK":
        raise RuntimeError(_imap_error_text(payload, default=f"Failed to mark messages deleted for UIDs {uid_set}."))


def _copy_messages_to_mailbox(client: imaplib.IMAP4, uids: list[str], destination_mailbox: str) -> None:
    uid_set = _uid_set(uids)
    status, payload = client.uid("copy", uid_set, destination_mailbox)
    if status != "OK":
        raise RuntimeError(
            _imap_error_text(payload, default=f"Failed to copy messages {uid_set} to mailbox {destination_mailbox}.")
        )


def _expunge_mailbox(client: imaplib.IMAP4, mailbox: str) -> None:
    status, payload = client.expunge()
    if status != "OK":
        raise RuntimeError(_imap_error_text(payload, default=f"Failed to expunge mailbox {mailbox}."))


def _fetch_message_summary(client: imaplib.IMAP4, uid: str) -> dict[str, Any]:
    status, payload = client.uid("fetch", uid, "(FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO CC DATE MESSAGE-ID)])")
    if status != "OK":
        raise RuntimeError(f"Failed to fetch message summary for UID {uid}.")
    header_bytes = b""
    flags: list[str] = []
    for item in payload or []:
        if isinstance(item, tuple):
            header_bytes = item[1] or b""
            flags = _flags_from_fetch_response(item[0])
    message = BytesParser(policy=policy.default).parsebytes(header_bytes)
    return {
        "uid": uid,
        "subject": str(message.get("Subject") or ""),
        "from": str(message.get("From") or ""),
        "to": str(message.get("To") or ""),
        "cc": str(message.get("Cc") or ""),
        "date": str(message.get("Date") or ""),
        "message_id": str(message.get("Message-ID") or ""),
        "flags": flags,
    }


def _fetch_full_message_bytes(client: imaplib.IMAP4, uid: str) -> bytes:
    status, payload = client.uid("fetch", uid, "(BODY.PEEK[])")
    if status != "OK":
        raise RuntimeError(f"Failed to fetch message UID {uid}.")
    for item in payload or []:
        if isinstance(item, tuple):
            return bytes(item[1] or b"")
    raise RuntimeError(f"Message UID {uid} did not return any content.")


def _message_details_payload(
    message: Message,
    *,
    uid: str,
    mailbox: str,
    body_limit_chars: int,
) -> dict[str, Any]:
    text_body, text_truncated = _message_body(message, subtype="plain", limit_chars=body_limit_chars)
    html_body, html_truncated = _message_body(message, subtype="html", limit_chars=body_limit_chars)
    attachments = _attachment_parts(message)
    return {
        "mailbox": mailbox,
        "uid": uid,
        "subject": str(message.get("Subject") or ""),
        "from": str(message.get("From") or ""),
        "to": str(message.get("To") or ""),
        "cc": str(message.get("Cc") or ""),
        "bcc": str(message.get("Bcc") or ""),
        "reply_to": str(message.get("Reply-To") or ""),
        "date": str(message.get("Date") or ""),
        "message_id": str(message.get("Message-ID") or ""),
        "headers": {key: str(value) for key, value in message.items()},
        "body_text": text_body,
        "body_text_truncated": text_truncated,
        "body_html": html_body,
        "body_html_truncated": html_truncated,
        "attachments": [
            {
                "index": index,
                "filename": part.get_filename() or "",
                "content_type": str(part.get_content_type() or "application/octet-stream"),
                "size": len(part.get_payload(decode=True) or b""),
            }
            for index, part in enumerate(attachments)
        ],
    }


def _message_body(message: Message, *, subtype: str, limit_chars: int) -> tuple[str, bool]:
    for part in message.walk():
        if part.is_multipart():
            continue
        if part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() != f"text/{subtype}":
            continue
        payload = part.get_payload(decode=True) or b""
        charset = str(part.get_content_charset() or "utf-8")
        text = payload.decode(charset, errors="replace")
        if len(text) > limit_chars:
            return text[: limit_chars - 3].rstrip() + "...", True
        return text, False
    return "", False


def _attachment_parts(message: Message) -> list[Message]:
    parts: list[Message] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        if part.get_filename() or part.get_content_disposition() == "attachment":
            parts.append(part)
    return parts


def _select_attachment(
    attachments: list[Message],
    *,
    attachment_index: int | None,
    attachment_filename: str | None,
) -> Message:
    if attachment_index is not None:
        if 0 <= attachment_index < len(attachments):
            return attachments[attachment_index]
        raise RuntimeError(f"Attachment index {attachment_index} is out of range.")
    if attachment_filename:
        for attachment in attachments:
            if (attachment.get_filename() or "") == attachment_filename:
                return attachment
        raise RuntimeError(f"Attachment '{attachment_filename}' was not found.")
    if len(attachments) == 1:
        return attachments[0]
    raise RuntimeError("Specify attachment_index or attachment_filename when multiple attachments are present.")


def _parse_mailbox_list_entry(raw_value: bytes | str) -> dict[str, Any]:
    text = _decode_imap_value(raw_value)
    flags_text = ""
    mailbox = text
    if text.startswith("(") and ")" in text:
        flags_text, _, remainder = text.partition(")")
        mailbox = remainder.strip()
    parts = mailbox.rsplit(" ", 1)
    if len(parts) == 2:
        delimiter = parts[0].strip().strip('"')
        name = parts[1].strip().strip('"')
    else:
        delimiter = "/"
        name = mailbox.strip().strip('"')
    flags = [item for item in flags_text.strip("()").split() if item]
    return {
        "name": name,
        "delimiter": delimiter,
        "flags": flags,
        "raw": text,
    }


def _flags_from_fetch_response(raw_value: bytes | str) -> list[str]:
    text = _decode_imap_value(raw_value)
    marker = "FLAGS ("
    if marker not in text:
        return []
    after = text.split(marker, 1)[1]
    flags_text, _, _ = after.partition(")")
    return [item for item in flags_text.split() if item]


def _imap_error_text(payload: Any, *, default: str) -> str:
    if isinstance(payload, (list, tuple)) and payload:
        first = payload[0]
        if first:
            return _decode_imap_value(first)
    return default


def _decode_imap_value(value: bytes | str) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _decode_capability(value: bytes | str) -> str:
    return _decode_imap_value(value).strip()


def _mailbox_name(value: object, *, default: str) -> str:
    return _required_text(_optional_text(value) or default, name="mailbox")


def _message_uid_list(arguments: dict[str, Any]) -> list[str]:
    raw_uids = arguments.get("uids")
    if raw_uids is None:
        return [_required_text(arguments.get("uid"), name="uid")]
    if isinstance(raw_uids, str):
        items = [part.strip() for part in raw_uids.split(",") if part.strip()]
    elif isinstance(raw_uids, list):
        items = [str(item or "").strip() for item in raw_uids if str(item or "").strip()]
    else:
        raise RuntimeError("email message operations require uids to be a string or array of strings.")
    if not items:
        raise RuntimeError("email message operations require at least one uid.")
    unique_items: list[str] = []
    for item in items:
        if item not in unique_items:
            unique_items.append(item)
    return unique_items


def _uid_set(uids: list[str]) -> str:
    if not uids:
        raise RuntimeError("email message operations require at least one uid.")
    return ",".join(uids)


def _required_text(value: object, *, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise RuntimeError(f"email tool requires a non-empty {name}.")
    return text


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _bounded_int(value: object, *, default: int, minimum: int, maximum: int) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        resolved = default
    return max(minimum, min(resolved, maximum))


def _address_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        items: list[str] = []
        for entry in value:
            text = str(entry or "").strip()
            if text:
                items.append(text)
        return items
    return []


def _attachment_payloads(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    attachments: list[dict[str, str]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise RuntimeError(f"Attachment {index} must be an object.")
        filename = _required_text(item.get("filename"), name=f"attachments[{index}].filename")
        content_base64 = _required_text(
            item.get("content_base64") or item.get("content"),
            name=f"attachments[{index}].content_base64",
        )
        content_type = _optional_text(item.get("content_type")) or ""
        attachments.append(
            {
                "filename": filename,
                "content_base64": content_base64,
                "content_type": content_type,
            }
        )
    return attachments


def main(argv: list[str] | None = None) -> int:
    return EmailExecutorApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
