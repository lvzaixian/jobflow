from __future__ import annotations

import imaplib
import re
import smtplib
from dataclasses import asdict
from email import policy
from email.parser import BytesParser
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from jobflow.delivery import email_delivery as email


@pytest.mark.parametrize("address", ["hr@example.com", "name+roles@jobs.example.cn", "a@b.technology"])
def test_valid_email(address):
    assert email.validate_email_address(address)


@pytest.mark.parametrize(
    "address",
    ["hr @example.com", " hr@example.com", "hr＠example.com", "hr@example。com",
     "hr@example.com，", "hr@example", "hr@@example.com", "hr@-example.com",
     "hr..jobs@example.com", "hr@example.c", "hr@example.123", "hr@example.com\n", ""],
)
def test_invalid_email(address):
    assert not email.validate_email_address(address)


def test_chinese_mime_round_trip(tmp_path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    msg = email.build_mime_message(
        "applicant@example.com", "示例姓名", "hr@example.org",
        "应聘产品实习", "您好，附件是我的简历。", pdf, "示例姓名-产品实习.pdf",
    )
    wire = msg.as_bytes()
    assert b"=?utf-8?" in wire
    assert re.search(rb"filename\*(?:0\*)?=utf-8''", wire)
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert parsed["Subject"] == "应聘产品实习"
    assert parsed["From"].addresses[0].display_name == "示例姓名"
    assert parsed.get_body().get_content().strip() == "您好，附件是我的简历。"
    attachment, = parsed.iter_attachments()
    assert attachment.get_filename() == "示例姓名-产品实习.pdf"
    assert attachment.get_content_type() == "application/pdf"
    assert attachment.get_payload(decode=True) == pdf.read_bytes()


@pytest.fixture
def message(tmp_path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    return email.build_mime_message(
        "applicant@example.com", "示例姓名", "hr@example.org", "实习申请", "您好",
        pdf,
    )


def mock_imap(entries=()):
    factory = Mock()
    client = factory.return_value
    client.login.return_value = "OK", [b"authenticated"]
    client._simple_command.return_value = "OK", [b"ID completed"]
    client.list.return_value = "OK", list(entries)
    client.append.return_value = "OK", [b"[APPENDUID 77 81] saved"]
    return factory, client


@pytest.mark.parametrize("provider", ["163", "126"])
def test_netease_id_precedes_draft_append_and_localized_fallback(provider, message):
    account = email.MailAccountConfig(provider, "applicant@example.com", "mock-secret")
    factory, client = mock_imap()
    client.append.side_effect = [("NO", [b"missing folder"]), ("OK", [b"[APPENDUID 77 81] saved"])]
    receipt = email.save_draft_imap(account, message, imap_cls=factory)
    assert factory.call_args.args == (f"imap.{provider}.com", 993)
    assert factory.call_args.kwargs["ssl_context"].check_hostname
    assert [call[0] for call in client.method_calls] == [
        "login", "_simple_command", "list", "append", "append", "logout",
    ]
    client.login.assert_called_once_with("applicant@example.com", "mock-secret")
    client._simple_command.assert_called_once_with(
        "ID", '("name" "jobflow" "version" "2.0" "vendor" "jobflow")',
    )
    assert [call.args[:2] for call in client.append.call_args_list] == [
        (b"Drafts", r"(\Draft)"), (b"&g0l6P3ux-", r"(\Draft)"),
    ]
    assert client.append.call_args.args[3] == message.as_bytes()
    assert receipt == {
        "status": "draft_saved", "transport": "imap", "mailbox": "&g0l6P3ux-",
        "uidvalidity": 77, "uid": 81, "delivery_outcome": "draft_saved", "draft_outcome": "draft_saved",
    }


def test_imap_prefers_special_use_drafts(message):
    account = email.MailAccountConfig("gmail", "applicant@example.com", "mock-secret")
    factory, client = mock_imap([br'(\HasNoChildren \Drafts) "/" "[Gmail]/My Drafts"'])
    email.save_draft_imap(account, message, imap_cls=factory)
    client._simple_command.assert_not_called()
    assert client.append.call_args.args[0] == b'"[Gmail]/My Drafts"'


def test_smtp_send_and_sent_folder_sync(message):
    account = email.MailAccountConfig("163", "applicant@example.com", "mock-secret")
    smtp = Mock()
    smtp.return_value.send_message.return_value = {}
    imap, client = mock_imap([br'(\HasNoChildren \Sent) "/" "Sent Messages"'])
    receipt = email.send_email_smtp(account, message, smtp_cls=smtp, imap_cls=imap)
    assert smtp.call_args.args == ("smtp.163.com", 465)
    assert smtp.call_args.kwargs["context"].check_hostname
    smtp.return_value.login.assert_called_once_with(account.address, "mock-secret")
    smtp.return_value.send_message.assert_called_once_with(message)
    smtp.return_value.quit.assert_called_once_with()
    client.append.assert_called_once_with(b'"Sent Messages"', r"(\Seen)", None, message.as_bytes())
    assert receipt["status"] == "sent"
    assert receipt["sent_folder_synced"] is True
    assert receipt["uid"] == 81


def test_sent_copy_failure_keeps_successful_smtp_receipt(message):
    secret = "fake-auth-code"
    account = email.MailAccountConfig("126", "applicant@example.com", secret)
    smtp = Mock()
    smtp.return_value.send_message.return_value = {}
    imap, client = mock_imap()
    client.login.side_effect = imaplib.IMAP4.error(secret)
    receipt = email.send_email_smtp(account, message, smtp_cls=smtp, imap_cls=imap)
    assert receipt["status"] == "sent"
    assert receipt["sent_folder_synced"] is False
    assert "sent_sync_error" in receipt
    assert secret not in repr(receipt)
    smtp.return_value.send_message.assert_called_once()


def test_smtp_error_does_not_echo_server_response(message):
    secret = "fake-auth-code"
    account = email.MailAccountConfig("126", "applicant@example.com", secret)
    smtp = Mock()
    smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, secret.encode())
    with pytest.raises(RuntimeError, match="SMTP") as error:
        email.send_email_smtp(account, message, smtp_cls=smtp)
    assert secret not in str(error.value)
    smtp.return_value.send_message.assert_not_called()


def test_mail_env_parser_warns_and_protects_secret(tmp_path):
    secret = "secret#has=punctuation"
    path = tmp_path / "mail.env"
    config = (
        "# demo\nMAIL_PROVIDER=qq\nMAIL_ADDRESS=applicant@example.com\n"
        f"MAIL_AUTH_CODE='{secret}'\nMAIL_FROM_NAME=示例姓名\nSMTP_PORT=2465\n"
    )
    path.write_text(config, encoding="utf-8")
    path.chmod(0o644)
    with pytest.warns(UserWarning, match="chmod 600") as warning:
        account = email.load_mail_account(path)
    assert secret not in str(warning[0].message)
    assert account.auth_code == secret
    assert secret not in repr(account)
    assert "auth_code" not in asdict(account)
    assert (account.smtp_host, account.smtp_port) == ("smtp.qq.com", 2465)
    assert (account.imap_host, account.imap_port) == ("imap.qq.com", 993)
    assert account.from_name == "示例姓名"

    path.chmod(0o600)
    path.write_text(config + f"IMAP_PORT={secret}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="valid TCP ports") as error:
        email.load_mail_account(path)
    assert secret not in str(error.value)
    path.write_text(config + secret + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 7") as error:
        email.load_mail_account(path)
    assert secret not in str(error.value)


def test_gmail_draft_and_explicit_send_via_cli(tmp_path):
    attachment = tmp_path / "示例简历.pdf"
    attachment.touch()
    runner = Mock(return_value=CompletedProcess([], 0, '{"id":"example-id"}', ""))
    draft = email.save_draft_gmail_cli("hr@example.org", "申请", "您好", attachment, runner)
    assert draft == {"status": "draft_saved", "transport": "gmail_cli", "id": "example-id",
                     "delivery_outcome": "draft_saved", "draft_outcome": "draft_saved"}
    assert runner.call_args.args[0] == [
        "gmail", "mutate", "create-draft", "--json", "--to", "hr@example.org",
        "--subject", "申请", "--body", "您好", "--file", str(attachment.resolve()),
    ]
    sent = email.send_email_gmail_cli("hr@example.org", "申请", "-正文", runner)
    assert sent["status"] == "sent"
    assert runner.call_args.args[0] == [
        "gmail", "mutate", "send", "--json", "--to", "hr@example.org",
        "--subject", "申请", "--body=-正文",
    ]


def test_presend_manifest_validates_and_escapes_cells():
    manifest = email.format_presend_manifest([
        {"company": "示例公司", "role": "产品 | 实习", "to": "hr@example.com",
         "subject": "实习申请\n示例姓名", "attachment_name": "示例简历.pdf"},
        {"company_name": "另一公司", "job_title": "研发实习", "email_to": "hr＠example.com",
         "email_subject": "申请", "attachment_name": "简历.pdf", "email_valid": True},
    ])
    assert manifest.splitlines() == [
        "| Company | Role | To | Subject | Attachment | Email valid |",
        "| --- | --- | --- | --- | --- | --- |",
        r"| 示例公司 | 产品 \| 实习 | hr@example.com | 实习申请 示例姓名 | 示例简历.pdf | Yes |",
        "| 另一公司 | 研发实习 | hr＠example.com | 申请 | 简历.pdf | No |",
    ]
