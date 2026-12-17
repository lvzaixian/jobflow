from __future__ import annotations

import base64
import binascii
import csv
import errno
import hashlib
import imaplib
import json
import mimetypes
import os
import re
import shutil
import smtplib
import socket
import ssl
import stat
import subprocess
import time
from tempfile import TemporaryDirectory
import warnings
from contextlib import contextmanager, suppress
from dataclasses import InitVar, dataclass
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate
from html import escape
from io import StringIO
from pathlib import Path
from typing import Iterable, Mapping, Optional

from ..db import _upsert, to_json
from ..normalize import utc_now_iso
from ..paths import atomic_write_text, safe_json_loads


_PROVIDERS = {
    "163": ("smtp.163.com", "imap.163.com", "Drafts", "Sent Messages"),
    "126": ("smtp.126.com", "imap.126.com", "Drafts", "Sent Messages"),
    "qq": ("smtp.qq.com", "imap.qq.com", "Drafts", "Sent Messages"),
    "gmail": ("smtp.gmail.com", "imap.gmail.com", "[Gmail]/Drafts", "[Gmail]/Sent Mail"),
    "custom": ("", "", "Drafts", "Sent"),
}
_TIMEOUT = 30
_LOCAL_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_{}|~\x60-]+"
_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_EMAIL = re.compile(
    rf"{_LOCAL_ATOM}(?:\.{_LOCAL_ATOM})*@(?:{_DOMAIN_LABEL}\.)+(?:[A-Za-z]{{2,63}}|xn--[A-Za-z0-9-]{{1,58}}[A-Za-z0-9])"
)
_LIST_ENTRY = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?:NIL|"(?:\\.|[^"\\])*")\s+(?P<mailbox>.+)$'
)


def validate_email_address(addr: str) -> bool:
    """Check a single ASCII mailbox address as it appears in a job posting."""
    return (
        isinstance(addr, str)
        and len(addr) <= 254
        and _EMAIL.fullmatch(addr) is not None
        and len(addr.split("@", 1)[0]) <= 64
    )


@dataclass(frozen=True)
class MailAccountConfig:
    provider: str
    address: str
    auth_code: InitVar[str]
    smtp_host: str = ""
    smtp_port: int = 465
    imap_host: str = ""
    imap_port: int = 993
    from_name: str = ""
    smtp_security: str = ""

    def __post_init__(self, auth_code: str) -> None:
        if self.provider not in _PROVIDERS:
            raise ValueError("Invalid MAIL_PROVIDER")
        if not validate_email_address(self.address):
            raise ValueError("Invalid MAIL_ADDRESS")
        if not isinstance(auth_code, str) or not auth_code.strip():
            raise ValueError("Missing MAIL_AUTH_CODE")
        if not all(isinstance(port, int) and 1 <= port <= 65535
                   for port in (self.smtp_port, self.imap_port)):
            raise ValueError("SMTP_PORT and IMAP_PORT must be valid TCP ports")
        security = self.smtp_security or ("starttls" if self.smtp_port == 587 else "ssl")
        if security not in ("ssl", "starttls"):
            raise ValueError("Invalid SMTP_SECURITY")
        object.__setattr__(self, "smtp_security", security)
        smtp, imap, _, _ = _PROVIDERS[self.provider]
        hosts = (("smtp_host", self.smtp_host or smtp), ("imap_host", self.imap_host or imap))
        for field_name, host in hosts:
            if not isinstance(host, str) or not host or any(character.isspace() for character in host):
                raise ValueError("SMTP_HOST and IMAP_HOST must be valid hostnames")
            object.__setattr__(self, field_name, host)
        if any(not isinstance(value, str) or any(c in value for c in "\r\n\x00")
               for value in (auth_code, self.from_name, self.smtp_host, self.imap_host)):
            raise ValueError("Invalid mail configuration value")
        # InitVar keeps credentials out of both repr() and dataclasses.asdict().
        object.__setattr__(self, "auth_code", auth_code)


def load_mail_account(
    path: Optional[Path] = None, *, repo_root: Path = Path(__file__).resolve().parents[2],
) -> MailAccountConfig:
    """Load a local KEY=VALUE file without echoing its values in diagnostics."""
    path = Path(path) if path is not None else Path(repo_root) / ".local/mail.env"
    values = {}
    known_keys = {
        "MAIL_PROVIDER", "MAIL_ADDRESS", "MAIL_AUTH_CODE", "SMTP_HOST", "SMTP_PORT",
        "IMAP_HOST", "IMAP_PORT", "MAIL_FROM_NAME", "SMTP_SECURITY",
    }
    try:
        with path.open(encoding="utf-8-sig") as env_file:
            if os.name == "posix" and stat.S_IMODE(os.fstat(env_file.fileno()).st_mode) & 0o077:
                warnings.warn("mail.env is accessible to other users. Use chmod 600.", UserWarning, stacklevel=2)
            for line_number, line in enumerate(env_file, 1):
                line = line.rstrip("\r\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                key, separator, value = line.partition("=")
                key = key.strip()
                if key != "MAIL_AUTH_CODE":
                    value = value.strip()
                if not separator or key not in known_keys or key in values:
                    raise ValueError(f"Invalid mail.env entry on line {line_number}")
                if value.startswith(("'", '"')):
                    if len(value) < 2 or value[0] != value[-1]:
                        raise ValueError(f"Invalid mail.env quoting on line {line_number}")
                    value = value[1:-1]
                values[key] = value
    except UnicodeError:
        raise ValueError("mail.env must contain UTF-8 text") from None

    try:
        smtp_port = int(values.get("SMTP_PORT", "465"))
        imap_port = int(values.get("IMAP_PORT", "993"))
    except ValueError:
        raise ValueError("SMTP_PORT and IMAP_PORT must be valid TCP ports") from None
    provider = values.get("MAIL_PROVIDER", "").lower()
    code = values.get("MAIL_AUTH_CODE", "")
    if provider in {"gmail", "qq", "163", "126"} and re.fullmatch(r"[A-Za-z0-9]{4}(?: [A-Za-z0-9]{4}){3}", code):
        code = code.replace(" ", "")
    return MailAccountConfig(
        provider=provider,
        address=values.get("MAIL_ADDRESS", ""),
        auth_code=code,
        smtp_host=values.get("SMTP_HOST", ""),
        smtp_port=smtp_port,
        smtp_security=values.get("SMTP_SECURITY", ""),
        imap_host=values.get("IMAP_HOST", ""),
        imap_port=imap_port,
        from_name=values.get("MAIL_FROM_NAME", ""),
    )


class SMTPAuthError(RuntimeError):
    """The server rejected SMTP authentication before sending."""


class DeliveryOutcomeUnknownError(RuntimeError):
    """Delivery may have succeeded and needs reconciliation."""


class DeliveryRejectedError(RuntimeError):
    """Delivery failed before acceptance was possible."""


def decode_imap_utf7(mailbox: str) -> str:
    """Decode IMAP modified UTF-7, leaving malformed names intact."""
    if "&" not in mailbox or not mailbox.isascii():
        return mailbox
    original = mailbox
    decoded = []
    while "&" in mailbox:
        plain, _, shifted = mailbox.partition("&")
        encoded, end, rest = shifted.partition("-")
        if not end or not re.fullmatch(r"[A-Za-z0-9+,]*", encoded):
            return original
        decoded.append(plain)
        if not encoded:
            decoded.append("&")
        else:
            wire = encoded.replace(",", "/")
            try:
                data = base64.b64decode(wire + "=" * (-len(wire) % 4), validate=True)
                value = data.decode("utf-16-be")
                if (base64.b64encode(data).decode("ascii").rstrip("=") != wire
                        or any(" " <= character <= "~" for character in value)):
                    return original
                decoded.append(value)
            except (binascii.Error, UnicodeError):
                return original
        mailbox = rest
    return "".join(decoded) + mailbox


def _validate_letter(to_addr, subject, body):
    if not validate_email_address(to_addr):
        raise ValueError("Invalid recipient email address")
    if not isinstance(subject, str) or not subject.strip() or re.search(r"[\r\n\x00]", subject):
        raise ValueError("邮件主题不能为空或包含换行")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("邮件正文不能为空")


def _attachment_data(attachment_path, attachment_name, extra_attachments):
    from ..m3.materials import ATTACHMENT_LIMIT, open_attachment, validate_extra_attachments

    if not attachment_path or Path(attachment_path).suffix.lower() != ".pdf":
        raise ValueError("邮件必须附上简历 PDF")
    entries = [{"path": attachment_path, "name": attachment_name}, *(extra_attachments or ())]
    entries = [dict(entry) if isinstance(entry, Mapping) else {"path": entry} for entry in entries]
    validate_extra_attachments([{**entry, "status": "attached"} for entry in entries])
    remaining = ATTACHMENT_LIMIT
    result = []
    for index, entry in enumerate(entries):
        with open_attachment(entry["path"]) as (resolved, handle, _):
            if not index and resolved.suffix.lower() != ".pdf":
                raise ValueError("邮件必须附上简历 PDF")
            data = handle.read(remaining + 1)
            remaining -= len(data)
        if remaining < 0:
            raise ValueError("附件总大小超过 10 MB")
        name = entry.get("display_name") or entry.get("name") or resolved.name
        if re.search(r"[/\\\x00-\x1f\x7f]", name) or name in {".", ".."}:
            raise ValueError("Attachment name must be a filename")
        result.append((resolved, data, {"name": name, "size_bytes": len(data),
                                        "sha256": hashlib.sha256(data).hexdigest()}))
    return result


def delivery_message_id(from_addr, to_addr, subject, body, manifest, *, delivery_key=""):
    values = [from_addr, to_addr, subject, body, manifest, delivery_key]
    fingerprint = hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()
    return f"<{fingerprint}@{from_addr.rsplit('@', 1)[-1]}>"


def build_mime_message(
    from_addr: str,
    from_name: str,
    to_addr: str,
    subject: str,
    body: str,
    attachment_path: Optional[Path] = None,
    attachment_name: Optional[str] = None,
    extra_attachments: list[Path | Mapping] | None = None,
    *, delivery_key: str = "",
) -> EmailMessage:
    if not validate_email_address(from_addr):
        raise ValueError("Invalid sender email address")
    _validate_letter(to_addr, subject, body)
    attachments = _attachment_data(attachment_path, attachment_name, extra_attachments)
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = Address(display_name=from_name, addr_spec=from_addr)
    msg["To"] = Address(addr_spec=to_addr)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg.attachments_manifest = [details for _, _, details in attachments]
    msg["Message-ID"] = delivery_message_id(
        from_addr, to_addr, subject, body, msg.attachments_manifest, delivery_key=delivery_key,
    )
    msg.set_content(body, charset="utf-8", cte="quoted-printable")
    for path, data, details in attachments:
        name = details["name"]
        media_type = mimetypes.guess_type(name)[0] or mimetypes.guess_type(path.name)[0]
        maintype, subtype = (media_type or "application/octet-stream").split("/", 1)
        msg.add_attachment(data, maintype, subtype, filename=name)
    return msg


def _netease_imap_id(client: imaplib.IMAP4_SSL) -> None:
    imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED"))
    status, _ = client._simple_command("ID", '("name" "jobflow" "version" "2.0" "vendor" "jobflow")')
    if status != "OK":
        raise imaplib.IMAP4.error("NetEase IMAP ID failed")


@contextmanager
def _imap_connection(account: MailAccountConfig, imap_cls):
    client = imap_cls(
        account.imap_host, account.imap_port, ssl_context=ssl.create_default_context(), timeout=_TIMEOUT,
    )
    client.debug = 0
    try:
        status, _ = client.login(account.address, account.auth_code)
        if status != "OK":
            raise imaplib.IMAP4.error("IMAP login failed")
        if account.provider in {"163", "126"}:
            _netease_imap_id(client)
        yield client
    finally:
        with suppress(OSError, imaplib.IMAP4.error):
            client.logout()


def _quote_mailbox(mailbox: bytes) -> bytes:
    if re.fullmatch(rb"[A-Za-z0-9&./_-]+", mailbox):
        return mailbox
    return b'"' + mailbox.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def _mailboxes(client, account: MailAccountConfig, draft: bool, *, listed_only: bool = False) -> Iterable[bytes]:
    preferred = _PROVIDERS[account.provider][2 if draft else 3].encode("ascii")
    fallbacks = (b"Drafts", b"&g0l6P3ux-") if draft else (
        b"Sent Messages", b"Sent", b"Sent Mail", b"Sent Items", b"&XfJT0ZAB-", b"INBOX.Sent",
    )
    special_use = b"\\drafts" if draft else b"\\sent"
    flagged = []
    named = {}
    try:
        status, entries = client.list()
    except imaplib.IMAP4.error:
        status, entries = "NO", []
    if status == "OK":
        for entry in entries or []:
            # imaplib returns literal LIST names in a (line, literal) tuple.
            line = entry[0] if isinstance(entry, tuple) else entry
            match = _LIST_ENTRY.fullmatch(line) if isinstance(line, bytes) else None
            if not match:
                continue
            flags = match["flags"].lower().split()
            if b"\\noselect" in flags:
                continue
            mailbox = match["mailbox"]
            if isinstance(entry, tuple):
                mailbox = _quote_mailbox(entry[1])
            key = mailbox.strip(b'"').lower()
            named[key] = mailbox
            if special_use in flags:
                flagged.append(mailbox)
    candidates = [*flagged, *(named.get(name.lower(), _quote_mailbox(name))
                               for name in (preferred, *fallbacks)
                               if not listed_only or name.lower() in named)]
    return dict.fromkeys(candidates)


def _append_message(account, msg, imap_cls, *, draft: bool) -> dict:
    try:
        with _imap_connection(account, imap_cls or imaplib.IMAP4_SSL) as client:
            flags = r"(\Draft)" if draft else r"(\Seen)"
            wire = msg.as_bytes(policy=policy.SMTP)
            for mailbox in _mailboxes(client, account, draft):
                status, data = client.append(mailbox, flags, None, wire)
                if status == "OK":
                    name = mailbox.strip(b'"').decode("ascii", errors="replace")
                    receipt = {"mailbox": name}
                    for item in data or []:
                        match = re.search(rb"\[APPENDUID ([0-9]+) ([0-9]+)\]", item or b"")
                        if match:
                            receipt.update(uidvalidity=int(match[1]), uid=int(match[2]))
                            break
                    return receipt
                if status != "NO":
                    break
    except (OSError, imaplib.IMAP4.error):
        raise RuntimeError("IMAP connection, login, or append failed") from None
    raise RuntimeError("IMAP server did not accept the message in any matching folder")


def save_draft_imap(account: MailAccountConfig, msg: EmailMessage, imap_cls=None) -> dict:
    return {"status": "draft_saved", "delivery_outcome": "draft_saved", "draft_outcome": "draft_saved", "transport": "imap", **_append_message(account, msg, imap_cls, draft=True)}


def _open_smtp(account, smtp_cls=None):
    context = ssl.create_default_context()
    if account.smtp_security == "ssl":
        return (smtp_cls or smtplib.SMTP_SSL)(account.smtp_host, account.smtp_port, context=context, timeout=_TIMEOUT)
    client = (smtp_cls or smtplib.SMTP)(account.smtp_host, account.smtp_port, timeout=_TIMEOUT)
    try:
        if client.ehlo()[0] != 250:
            raise smtplib.SMTPException("SMTP EHLO failed")
        if client.starttls(context=context)[0] != 220 or client.ehlo()[0] != 250:
            raise smtplib.SMTPException("SMTP STARTTLS negotiation failed")
        return client
    except BaseException:
        with suppress(Exception):
            client.close()
        raise


def _smtp_connect(account, smtp_cls):
    for attempt in range(2):
        client = None
        try:
            client = _open_smtp(account, smtp_cls)
            client.login(account.address, account.auth_code)
            return client
        except (OSError, smtplib.SMTPException) as error:
            if client is not None:
                with suppress(Exception):
                    client.close()
            code = getattr(error, "smtp_code", None)
            if isinstance(error, smtplib.SMTPAuthenticationError) or code == 535:
                raise SMTPAuthError("SMTP 登录失败，请检查邮箱授权码") from None
            transient = (
                code == 421
                or isinstance(error, (TimeoutError, ConnectionError, ssl.SSLEOFError,
                                      smtplib.SMTPServerDisconnected))
                or isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN
                or getattr(error, "errno", None) in {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ETIMEDOUT}
            )
            if not transient or attempt:
                raise DeliveryRejectedError("SMTP 连接或登录失败") from None
            time.sleep(1)


def send_email_smtp(
    account: MailAccountConfig, msg: EmailMessage, *, sync_sent_folder: bool = True,
    smtp_cls=None, imap_cls=None, on_smtp_sent=None,
) -> dict:
    """Commit SMTP acceptance before synchronizing the IMAP Sent copy."""
    client = _smtp_connect(account, smtp_cls)
    receipt = {
        "status": "sent", "transport": "smtp", "message_id": str(msg.get("Message-ID", "")),
        "sent_folder_synced": False, "mailbox_decoded": "", "uid": None,
        "attachments_manifest": getattr(msg, "attachments_manifest", []),
    }
    try:
        try:
            refused = client.send_message(msg)
        except smtplib.SMTPResponseException as error:
            if error.smtp_code == 421:
                raise DeliveryOutcomeUnknownError("SMTP 发送时连接中断，需核对投递结果") from None
            raise DeliveryRejectedError("SMTP 服务器明确拒绝发送") from None
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError):
            raise DeliveryRejectedError("SMTP 服务器未接受收件人或邮件格式") from None
        except (OSError, smtplib.SMTPException):
            raise DeliveryOutcomeUnknownError("SMTP 发送结果未知，需核对投递结果") from None
        if refused:
            raise DeliveryOutcomeUnknownError("SMTP 仅接受部分收件人，需核对投递结果")
        if on_smtp_sent is not None:
            on_smtp_sent(dict(receipt))
    finally:
        with suppress(Exception):
            client.quit()
    if account.provider == "gmail":
        receipt["sent_archive"] = "provider_managed"
    elif sync_sent_folder:
        try:
            sent = _append_message(account, msg, imap_cls, draft=False)
            receipt.update(sent, mailbox_decoded=decode_imap_utf7(sent["mailbox"]), sent_folder_synced=True, sent_archive="imap_verified")
        except Exception:
            receipt["sent_sync_error"] = "imap_sync_failed"
    return receipt


def _run_gmail(operation, to_addr, subject, body, paths, runner) -> dict:
    command = ["gmail", "mutate", operation, "--json"]
    options = [("--to", to_addr), ("--subject", subject), ("--body", body)]
    if paths:
        # The CLI uses a CSV parser for --file.
        value = StringIO()
        csv.writer(value, lineterminator="\r\n").writerow([str(path) for path in paths])
        options.append(("--file", value.getvalue().removesuffix("\r\n")))
    for flag, value in options:
        command.append(f"{flag}={value}" if value.startswith("-") else flag)
        if not value.startswith("-"):
            command.append(value)
    try:
        result = (runner or subprocess.run)(
            command, capture_output=True, text=True, timeout=_TIMEOUT, check=True,
        )
    except (FileNotFoundError, PermissionError):
        raise DeliveryRejectedError(f"Gmail CLI {operation} could not start") from None
    except (OSError, subprocess.SubprocessError):
        raise DeliveryOutcomeUnknownError(f"Gmail CLI {operation} outcome is unknown") from None
    if result.returncode:
        raise DeliveryOutcomeUnknownError(f"Gmail CLI {operation} outcome is unknown")
    receipt = {"status": "draft_saved" if operation == "create-draft" else "sent", "transport": "gmail_cli"}
    if operation == "create-draft":
        receipt.update(delivery_outcome="draft_saved", draft_outcome="draft_saved")
    else:
        receipt.update(sent_archive="provider_managed", sent_folder_synced=False)
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError):
        return receipt
    if isinstance(payload, dict):
        entity = payload.get("draft") if operation == "create-draft" else payload.get("message")
        identity = payload.get("id") or (entity.get("id") if isinstance(entity, dict) else None)
        if isinstance(identity, str) and identity:
            receipt["id"] = identity
    return receipt


def prepare_gmail_attachments(attachment_path, extra_attachments, directory, *, attachment_name=None):
    # Gmail reads filenames later in another process, so keep a private copy of the validated bytes.
    paths, manifest = [], []
    for index, (_, data, details) in enumerate(_attachment_data(attachment_path, attachment_name, extra_attachments)):
        bucket = directory / str(index)
        bucket.mkdir(mode=0o700)
        path = bucket / details["name"]
        with path.open("xb") as output:
            if os.name == "posix":
                os.fchmod(output.fileno(), 0o600)
            output.write(data)
        paths.append(path)
        manifest.append(details)
    return paths, manifest


def _gmail_cli(operation, to_addr, subject, body, attachment_path, runner, *,
                extra_attachments: list[Path | Mapping] | None = None, attachment_name=None) -> dict:
    _validate_letter(to_addr, subject, body)
    with TemporaryDirectory(prefix="jobflow-gmail-") as temporary:
        files, manifest = prepare_gmail_attachments(attachment_path, extra_attachments, Path(temporary),
                                                    attachment_name=attachment_name)
        receipt = _run_gmail(operation, to_addr, subject, body, files, runner)
    return {**receipt, "attachments_manifest": manifest}


def save_draft_gmail_cli(
    to_addr: str, subject: str, body: str, attachment_path: Optional[Path] = None, runner=None,
    *, extra_attachments: list[Path | Mapping] | None = None, attachment_name: str | None = None,
) -> dict:
    if extra_attachments is not None or attachment_name is not None:
        return _gmail_cli("create-draft", to_addr, subject, body, attachment_path, runner,
                          extra_attachments=extra_attachments, attachment_name=attachment_name)
    _validate_letter(to_addr, subject, body)
    files = [path for path, _, _ in _attachment_data(attachment_path, None, None)]
    return _run_gmail("create-draft", to_addr, subject, body, files, runner)


def send_email_gmail_cli(to_addr: str, subject: str, body: str, runner=None) -> dict:
    """Send an explicitly requested text-only message outside M4."""
    _validate_letter(to_addr, subject, body)
    return _run_gmail("send", to_addr, subject, body, [], runner)


def save_application_draft(db, opportunity_id, *, provider, mailbox, message_id, save, verify_item=None):
    """Claim the shared email intent before trying a provider draft operation."""
    from uuid import uuid4

    key = f"delivery.inflight:{opportunity_id}"
    batch_id = uuid4().hex
    now = utc_now_iso()
    intent = {"channel": "email", "state": "sending", "operation": "draft",
              "batch_id": batch_id, "started_at": now, "message_id": message_id}
    with db.write_transaction() as con:
        opportunity = db.get_opportunity(opportunity_id)
        material = db.get_material(opportunity_id)
        if (not opportunity or opportunity["status"] == "applied" or not material
                or material["channel_type"] != "email" or material["review_status"] != "approved"):
            raise ValueError("当前岗位没有可存草稿的已批准邮件材料")
        if verify_item and not verify_item():
            raise ValueError("材料或投递路线已更新，请重新运行 m4 plan")
        locks = list(db._delivery_locks(opportunity_id))
        for _, _, _, lock in locks:
            if lock.get("channel") == "email" and lock["state"] == "draft_saved":
                return {"status": "draft_saved", "delivery_outcome": "draft_saved",
                        "draft_outcome": "already_exists", **lock.get("provider_receipt", {})}
        if locks:
            raise ValueError("该岗位已有投递操作，请等待或运行 m4 reconcile")
        _upsert(con, "meta", "key", {"key": key, "value": to_json(intent), "updated_at": now})
    try:
        receipt = save()
        if not isinstance(receipt, dict) or receipt.get("status") != "draft_saved":
            raise DeliveryOutcomeUnknownError("草稿结果未知，请核对邮箱草稿箱")
    except DeliveryRejectedError:
        with db.write_transaction() as con:
            con.execute("DELETE FROM meta WHERE key=? AND json_extract(value, '$.batch_id')=?", (key, batch_id))
        raise
    except Exception:
        with db.write_transaction() as con:
            con.execute("UPDATE meta SET value=?, updated_at=? WHERE key=? AND json_extract(value, '$.batch_id')=?",
                        (to_json({**intent, "state": "outcome_unknown"}), utc_now_iso(), key, batch_id))
        raise DeliveryOutcomeUnknownError("草稿结果未知，请核对邮箱草稿箱") from None
    identity = {name: receipt[name] for name in ("id", "mailbox", "uid", "uidvalidity", "transport") if name in receipt}
    saved = {**intent, "state": "draft_saved", "provider": provider, "account_mailbox": mailbox,
             "provider_receipt": identity}
    with db.write_transaction() as con:
        con.execute("UPDATE meta SET value=?, updated_at=? WHERE key=? AND json_extract(value, '$.batch_id')=?",
                    (to_json(saved), utc_now_iso(), key, batch_id))
    return {**receipt, "delivery_outcome": "draft_saved", "draft_outcome": "draft_saved"}


def format_attachment_names(item: Mapping[str, object]) -> str:
    def sized(name, size):
        return f"{name} ({size} B)" if type(size) is int and size >= 0 else name

    name = item.get("attachment_name", "")
    primary_size = item.get("attachment_size_bytes", item.get("attachment_size", item.get("size_bytes")))
    names = [sized(name, primary_size)] if name else []
    for extra in item.get("extra_attachments") or ():
        if not isinstance(extra, Mapping) or extra.get("status") == "missing":
            continue
        path = extra.get("path")
        label = extra.get("name") or (Path(path).name if path else "")
        if label:
            names.append(sized(label, extra.get("size_bytes")))
    return ", ".join(names)


def format_presend_manifest(items: Iterable[Mapping[str, object]]) -> str:
    def cell(value: object) -> str:
        escaped = escape(str(value), quote=False).replace("\\", "\\\\").replace("|", r"\|")
        return " ".join(escaped.splitlines())

    rows = [
        "| Company | Role | To | Subject | Attachment | Email valid |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in items:
        address = item.get("to", item.get("email_to", ""))
        columns = (
            item.get("company", item.get("company_name", "")),
            item.get("role", item.get("job_title", "")),
            address,
            item.get("subject", item.get("email_subject", "")),
            format_attachment_names(item),
            "Yes" if validate_email_address(address) and item.get("email_valid", True) else "No",
        )
        rows.append("| " + " | ".join(cell(value) for value in columns) + " |")
    return "\n".join(rows)


def infer_mail_provider(address: str) -> str:
    if not validate_email_address(address):
        return ""
    return {
        "163.com": "163", "126.com": "126", "qq.com": "qq",
        "foxmail.com": "qq", "gmail.com": "gmail",
    }.get(address.rsplit("@", 1)[1].lower(), "custom")


def write_mail_env(
    account: MailAccountConfig, *, path: Optional[Path] = None,
    repo_root: Path = Path(__file__).resolve().parents[2],
) -> Path:
    path = Path(path) if path is not None else Path(repo_root) / ".local/mail.env"
    values = {
        "MAIL_PROVIDER": account.provider, "MAIL_ADDRESS": account.address,
        "MAIL_AUTH_CODE": account.auth_code, "MAIL_FROM_NAME": account.from_name,
    }
    smtp, imap, _, _ = _PROVIDERS[account.provider]
    for key, value, default in (
        ("SMTP_HOST", account.smtp_host, smtp), ("SMTP_PORT", account.smtp_port, 465),
        ("SMTP_SECURITY", account.smtp_security, "starttls" if account.smtp_port == 587 else "ssl"),
        ("IMAP_HOST", account.imap_host, imap), ("IMAP_PORT", account.imap_port, 993),
    ):
        if value != default:
            values[key] = str(value)
    if any(any(c in value for c in "\r\n\x00") for value in values.values()):
        raise ValueError("邮箱配置字段不能包含换行或空字符")
    try:
        atomic_write_text(path, "".join(f'{key}="{value}"\n' for key, value in values.items()), mode=0o600)
    except UnicodeError:
        raise ValueError("邮箱配置字段必须是有效的 UTF-8 文本") from None
    return path


def verify_mail_account(account: MailAccountConfig, *, smtp_cls=None, imap_cls=None) -> dict:
    smtp_ok = imap_ok = False
    draft_folder = sent_folder = ""
    errors = []
    try:
        client = _open_smtp(account, smtp_cls)
        try:
            if hasattr(client, "set_debuglevel"):
                client.set_debuglevel(0)
            client.login(account.address, account.auth_code)
            smtp_ok = True
        finally:
            with suppress(Exception):
                client.quit()
    except ssl.SSLError:
        errors.append("SMTP 登录失败（TLS 握手失败，请检查 587 STARTTLS 或 465 SSL 配置）")
    except smtplib.SMTPAuthenticationError:
        errors.append("SMTP 登录失败，服务器拒绝认证，请检查邮箱授权码")
    except Exception:
        errors.append("SMTP 登录失败，请确认授权码正确且已开启 SMTP/IMAP 服务，并检查服务器地址和网络")
    try:
        with _imap_connection(account, imap_cls or imaplib.IMAP4_SSL) as client:
            imap_ok = True
            folders = [
                next(iter(_mailboxes(client, account, draft=draft, listed_only=True)), b"")
                for draft in (True, False)
            ]
            draft_folder, sent_folder = (
                folder.strip(b'"').decode("ascii", errors="replace").replace(account.auth_code, "[redacted]")
                for folder in folders
            )
        if not (draft_folder and sent_folder):
            errors.append("IMAP 未找到草稿箱或已发送目录，请确认邮箱已启用并同步这两个目录")
    except Exception:
        errors.append("IMAP 检查失败，请确认授权码正确且已开启 IMAP 服务，并检查邮箱目录权限")
    return {
        "ok": smtp_ok and imap_ok and not errors, "smtp_ok": smtp_ok, "imap_ok": imap_ok,
        "draft_folder": draft_folder, "sent_folder": sent_folder, "error": "；".join(errors),
    }


def check_gmail_cli() -> dict:
    return {"available": shutil.which("gmail") is not None}
