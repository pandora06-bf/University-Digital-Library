import asyncio
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from app.services import email_notifier as email


def test_send_html_reads_smtp_settings_from_dotenv(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "SMTP_HOST=smtp.example.test\nSMTP_FROM=library@example.test\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    for key in ("SMTP_HOST", "SMTP_FROM", "SMTP_USER", "SMTP_PASSWORD"):
        monkeypatch.setenv(key, "")

    connection_config = MagicMock()
    fast_mail = MagicMock()
    fast_mail.return_value.send_message = AsyncMock()
    monkeypatch.setitem(
        sys.modules,
        "fastapi_mail",
        SimpleNamespace(
            ConnectionConfig=connection_config,
            FastMail=fast_mail,
            MessageSchema=MagicMock(),
            MessageType=SimpleNamespace(html="html"),
        ),
    )
    with patch("app.services.email_notifier.render_template", return_value="<p>Reminder</p>"):
        sent = asyncio.run(
            email.send_html(
                "reader@example.edu.vn",
                "Reminder",
                "due_reminder.html",
                {"book_title": "Sách", "loan_code": "PM-1", "due_date": "11/11/2026"},
            )
        )

    assert sent is True
    assert connection_config.call_args.kwargs["MAIL_SERVER"] == "smtp.example.test"
    assert connection_config.call_args.kwargs["MAIL_FROM"] == "library@example.test"


def test_template_all_three_transactional_events(monkeypatch):
    monkeypatch.setenv("LIBRARY_URL", "https://library.example.edu.vn")
    base = email.context_base("Nguyễn Văn A")
    receipt = email.render_template("receipt.html", **base, receipt_id="BL-1", borrow_date="28/10/2026", due_date="11/11/2026", books=[{"title":"Sách", "author":"Tác giả", "loan_code":"PM-1"}])
    due = email.render_template("due_reminder.html", **base, book_title="Sách", loan_code="PM-1", due_date="11/11/2026")
    hold = email.render_template("hold_notice.html", **base, book_title="Sách", hold_code="GC-1", pickup_deadline="29/10/2026", pickup_location="Quầy mượn")
    assert "PM-1" in receipt and "Sách" in due and "GC-1" in hold


def test_local_date_uses_vietnam_timezone():
    assert email.local_date(datetime(2026, 10, 28, 0, 0)) == "28/10/2026, 07:00"


def test_fine_paid_supports_wallet_and_counter_payment_methods(monkeypatch):
    sent_messages = []
    monkeypatch.setattr(
        email,
        "send_sync",
        lambda recipient, subject, template, context: (
            sent_messages.append((recipient, subject, template, context)) or True
        ),
    )

    assert email.send_fine_paid(
        "reader@example.test", "Reader", "35000", 65000, "WALLET"
    ) is True
    assert email.send_fine_paid(
        "reader@example.test", "Reader", "35000", 65000, "CASH"
    ) is True

    wallet = sent_messages[0][3]
    counter = sent_messages[1][3]
    assert wallet["payment_method"] == "Thanh toán bằng tài khoản dịch vụ"
    assert wallet["balance"] == "65.000 VNĐ"
    assert counter["payment_method"] == "Thanh toán trực tiếp tại quầy"
    assert counter["balance"] is None
    assert sent_messages[0][2] == "fine_paid.html"
    assert sent_messages[1][2] == "fine_paid.html"


def test_topup_confirmation_uses_top_up_template_and_records_success(monkeypatch):
    from app.models.notification import EmailNotice

    sent_message = {}
    monkeypatch.setattr(
        email,
        "send_sync",
        lambda recipient, subject, template, context: (
            sent_message.update(
                recipient=recipient,
                subject=subject,
                template=template,
                context=context,
            )
            or True
        ),
    )

    class FakeSession:
        notice = None
        committed = False

        def add(self, notice):
            self.notice = notice

        def commit(self):
            self.committed = True

        def rollback(self):
            raise AssertionError("Unexpected database rollback")

        def close(self):
            pass

    db = FakeSession()
    monkeypatch.setattr("app.core.database.SessionLocal", lambda: db)

    sent = email.send_topup_confirmed(
        "reader@example.test",
        "Reader",
        "BANK-123",
        "TVABCDEFGH",
        70_000,
        datetime(2026, 11, 23, 13, 15),
        120_000,
    )

    assert sent is True
    assert sent_message["template"] == "top_up.html"
    assert sent_message["context"]["transaction_id"] == "BANK-123"
    assert sent_message["context"]["pay_code"] == "TVABCDEFGH"
    assert sent_message["context"]["amount"] == "70.000 VNĐ"
    assert sent_message["context"]["paid_at"] == "23/11/2026, 20:15"
    assert sent_message["context"]["balance_after"] == "120.000 VNĐ"
    assert isinstance(db.notice, EmailNotice)
    assert db.notice.event_key == "topup:BANK-123"
    assert db.notice.recipient == "reader@example.test"
    assert db.committed is True


def test_checkout_receipt_keeps_utc_timestamp_and_records_success(monkeypatch):
    from app.models.notification import EmailNotice
    from app.services import loan_service

    borrow_date = datetime(2026, 11, 23, 12, 30)
    due_date = datetime(2026, 12, 7, 12, 30)
    send_receipt = MagicMock(return_value=True)
    monkeypatch.setattr(email, "send_receipt", send_receipt)

    class FakeSession:
        notice = None
        committed = False

        def add(self, notice):
            self.notice = notice

        def commit(self):
            self.committed = True

        def rollback(self):
            raise AssertionError("Unexpected database rollback")

        def close(self):
            pass

    db = FakeSession()
    monkeypatch.setattr(loan_service, "SessionLocal", lambda: db)

    loan_service.send_checkout_receipt_email(
        "reader@example.test",
        123,
        "Test book",
        due_date,
        borrow_date=borrow_date,
    )

    assert send_receipt.call_args.args[5] == borrow_date
    assert send_receipt.call_args.args[6] == due_date
    assert isinstance(db.notice, EmailNotice)
    assert db.notice.event_key == "receipt:123"
    assert db.notice.recipient == "reader@example.test"
    assert db.committed is True


def test_site_url_rejects_insecure_public_domain(monkeypatch):
    monkeypatch.setenv("LIBRARY_URL", "http://public.example.com")
    import pytest
    with pytest.raises(ValueError):
        email.site_url("my-books")


class _FakeResponse:
    def __init__(self, status_code, text=""):
        self.status_code, self.text = status_code, text


def _fake_httpx(monkeypatch, responses, calls):
    import httpx

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            calls.append({"url": url, "json": json, "headers": headers})
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)


def _brevo_env(monkeypatch):
    monkeypatch.setenv("BREVO_API_KEY", "test-key")
    monkeypatch.setenv("SMTP_FROM", "library@example.edu.vn")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")


def test_brevo_api_used_instead_of_smtp_when_key_set(monkeypatch):
    """Render Free chặn cổng SMTP: có BREVO_API_KEY thì gửi qua HTTPS, không đụng tới SMTP."""
    _brevo_env(monkeypatch)
    calls = []
    _fake_httpx(monkeypatch, [_FakeResponse(201)], calls)
    with patch("fastapi_mail.FastMail") as fast_mail, \
            patch("app.services.email_notifier.render_template", return_value="<p>Hi</p>"):
        assert asyncio.run(email.send_html("reader@example.edu.vn", "Nhắc hạn", "due_reminder.html", {})) is True
        fast_mail.assert_not_called()
    assert calls[0]["url"] == email.BREVO_URL
    assert calls[0]["headers"]["api-key"] == "test-key"
    body = calls[0]["json"]
    assert body["sender"]["email"] == "library@example.edu.vn"
    assert body["to"] == [{"email": "reader@example.edu.vn"}]
    assert (body["subject"], body["htmlContent"]) == ("Nhắc hạn", "<p>Hi</p>")


def test_brevo_retries_network_error_but_not_client_error(monkeypatch):
    import httpx

    _brevo_env(monkeypatch)
    calls = []
    _fake_httpx(monkeypatch, [httpx.ConnectError("down"), _FakeResponse(201)], calls)
    with patch("app.services.email_notifier.render_template", return_value="<p>Hi</p>"):
        assert asyncio.run(email.send_html("reader@example.edu.vn", "S", "due_reminder.html", {})) is True
    assert len(calls) == 2

    calls.clear()
    _fake_httpx(monkeypatch, [_FakeResponse(401, "unauthorized")], calls)
    with patch("app.services.email_notifier.render_template", return_value="<p>Hi</p>"):
        assert asyncio.run(email.send_html("reader@example.edu.vn", "S", "due_reminder.html", {})) is False
    assert len(calls) == 1  # sai key: không thử lại vô ích


class _JsonResponse(_FakeResponse):
    def __init__(self, status_code, data):
        super().__init__(status_code, str(data))
        self._data = data

    def json(self):
        return self._data


def _relay_env(monkeypatch):
    monkeypatch.setenv("MAIL_RELAY_URL", "https://script.google.com/macros/s/test/exec")
    monkeypatch.setenv("MAIL_RELAY_SECRET", "relay-secret-1234567890")
    monkeypatch.setenv("BREVO_API_KEY", "test-key")  # relay được ưu tiên hơn Brevo và SMTP
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_FROM", "library@example.edu.vn")


def test_gmail_relay_preferred_and_sends_secret(monkeypatch):
    _relay_env(monkeypatch)
    calls = []
    _fake_httpx(monkeypatch, [_JsonResponse(200, {"ok": True, "remaining": 99})], calls)
    with patch("fastapi_mail.FastMail") as fast_mail, \
            patch("app.services.email_notifier.render_template", return_value="<p>Hi</p>"):
        assert asyncio.run(email.send_html("reader@example.edu.vn", "Biên lai", "receipt.html", {})) is True
        fast_mail.assert_not_called()
    assert len(calls) == 1 and calls[0]["url"] == "https://script.google.com/macros/s/test/exec"
    body = calls[0]["json"]
    assert (body["secret"], body["to"], body["subject"], body["html"]) == (
        "relay-secret-1234567890", "reader@example.edu.vn", "Biên lai", "<p>Hi</p>")


def test_gmail_relay_unauthorized_not_retried_but_script_error_is(monkeypatch):
    _relay_env(monkeypatch)
    calls = []
    _fake_httpx(monkeypatch, [_JsonResponse(200, {"ok": False, "error": "unauthorized"})], calls)
    with patch("app.services.email_notifier.render_template", return_value="<p>Hi</p>"):
        assert asyncio.run(email.send_html("reader@example.edu.vn", "S", "receipt.html", {})) is False
    assert len(calls) == 1

    calls.clear()
    _fake_httpx(monkeypatch, [_JsonResponse(200, {"ok": False, "retry": True, "error": "busy"}),
                              _JsonResponse(200, {"ok": True})], calls)
    with patch("app.services.email_notifier.render_template", return_value="<p>Hi</p>"):
        assert asyncio.run(email.send_html("reader@example.edu.vn", "S", "receipt.html", {})) is True
    assert len(calls) == 2


def test_gmail_relay_requires_secret(monkeypatch):
    _relay_env(monkeypatch)
    monkeypatch.setenv("MAIL_RELAY_SECRET", "")
    calls = []
    _fake_httpx(monkeypatch, [], calls)
    with patch("app.services.email_notifier.render_template", return_value="<p>Hi</p>"):
        assert asyncio.run(email.send_html("reader@example.edu.vn", "S", "receipt.html", {})) is False
    assert calls == []


def test_reserved_domain_is_skipped_without_smtp(monkeypatch):
    """@library.local (tài khoản mẫu) không gửi được: bỏ qua êm, không gọi SMTP, không ném lỗi."""
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_FROM", "library@example.test")
    with patch("fastapi_mail.FastMail") as fast_mail:
        assert asyncio.run(email.send_html("sv52400011@library.local", "S", "due_reminder.html", {})) is False
        fast_mail.assert_not_called()
    assert email.is_deliverable("reader@example.edu.vn") is True


def _capture_send(monkeypatch):
    sent = {}
    monkeypatch.setattr(email, "send_sync", lambda recipient, subject, template, context: sent.update(
        html=email.render_template(template, **context), subject=subject) or True)
    return sent


def test_all_transactional_templates_use_full_layout(monkeypatch):
    """Mọi email đều cùng khung lịch sự như biên lai mượn: thẻ trắng, tiêu đề, bảng thông tin, nút, chân trang."""
    monkeypatch.setenv("LIBRARY_URL", "https://library.example.edu.vn")
    monkeypatch.setenv("SUPPORT_EMAIL", "library@example.edu.vn")
    sent = _capture_send(monkeypatch)
    from datetime import date
    from decimal import Decimal

    cases = [
        (lambda: email.send_incident_notice("r@example.edu.vn", "Nguyễn Văn A", 2, "BOOK_DAMAGED", "75000.00"),
         ["BIÊN BẢN SỰ CỐ", "BB-2", "Tài liệu bị hư hỏng", "75.000 VNĐ"], ["BOOK_DAMAGED", "75000.00"]),
        (lambda: email.send_incident_notice("r@example.edu.vn", "A", 3, "BOOK_LOST", Decimal("150000")),
         ["Mất tài liệu", "150.000 VNĐ"], ["BOOK_LOST"]),
        (lambda: email.send_fine_paid("r@example.edu.vn", "A", "50000.00", 70000),
         ["XÁC NHẬN THANH TOÁN", "50.000 VNĐ", "70.000 VNĐ"], ["50000.00"]),
        (lambda: email.send_room_booking("r@example.edu.vn", "A", 12, "Phòng học nhóm 01", date(2026, 11, 30),
                                         "14:00:00-16:00:00"),
         ["XÁC NHẬN ĐẶT PHÒNG", "30/11/2026", "14:00 – 16:00", "Phòng học nhóm 01", "/rooms"], ["14:00:00"]),
        (lambda: email.send_temporary_password("r@example.edu.vn", "A", "52400099", "Tmp#1234"),
         ["THÔNG TIN TÀI KHOẢN", "52400099", "Tmp#1234", "/login"], []),
        (lambda: email.send_support_reply("r@example.edu.vn", "A", 7, "Hỏi giờ mở cửa", "7:00 – 21:00"),
         ["PHẢN HỒI HỖ TRỢ", "Hỏi giờ mở cửa", "7:00 – 21:00"], []),
    ]
    for send, must_have, must_not in cases:
        assert send() is True
        html = sent["html"]
        for marker in ("border-top:5px solid", "Xin chào", "Cần hỗ trợ?", "Email tự động từ", *must_have):
            assert marker in html, (sent["subject"], marker)
        for raw in must_not:
            assert raw not in html, (sent["subject"], raw)

    html = email.render_template("topup_confirmed.html", **email.context_base("A"), amount="70.000 VNĐ",
                                 balance="120.000 VNĐ")
    assert "XÁC NHẬN NẠP TIỀN" in html and "120.000 VNĐ" in html
