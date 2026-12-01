"""Email templates for 3-06. Dispatch only after the business transaction commits."""
import logging
import os
from datetime import timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

log = logging.getLogger(__name__)
VN = ZoneInfo("Asia/Ho_Chi_Minh")
TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "email"
environment = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=select_autoescape(["html", "xml"]), undefined=StrictUndefined)

def local_date(value):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(VN).strftime("%d/%m/%Y, %H:%M")

def site_url(path=""):
    base = os.getenv("LIBRARY_URL", "http://localhost:5173").rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")):
        raise ValueError("LIBRARY_URL phải dùng HTTPS hoặc HTTP localhost")
    if not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("LIBRARY_URL không hợp lệ")
    return base + "/" + path.lstrip("/")

def context_base(user_name):
    return {"user_name": user_name or "Bạn đọc", "library_name": os.getenv("LIBRARY_NAME", "Thư viện Số TDTU"),
            "support_email": os.getenv("SUPPORT_EMAIL", "library@example.edu.vn"),
            "library_url": site_url(), "my_books_url": site_url("my-books"),
            "pickup_url": site_url("my-books?tab=waitlist"), "wallet_url": site_url("wallet")}

def render_template(template, **context):
    allowed = {"receipt.html", "due_reminder.html", "hold_notice.html", "top_up.html", "room_booking.html", "incident.html", "topup_confirmed.html", "fine_paid.html", "temporary_password.html", "overdue_notice.html", "support_reply.html"}
    if template not in allowed:
        raise ValueError("Mẫu email không được hỗ trợ")
    return environment.get_template(template).render(**context)

def is_deliverable(recipient):
    """Địa chỉ có gửi được không (cùng quy tắc EmailStr của fastapi_mail). Tài khoản mẫu dùng @library.local:
    .local là tên miền dành riêng nên không bao giờ nhận thư; bỏ qua êm thay vì in traceback mỗi lần gửi."""
    from email_validator import EmailNotValidError, validate_email
    try:
        validate_email(recipient, check_deliverability=False)
        return True
    except EmailNotValidError:
        return False


BREVO_URL = "https://api.brevo.com/v3/smtp/email"


async def send_via_brevo(api_key, sender, recipient, subject, html, template):
    """Gửi qua API HTTPS của Brevo (cổng 443). Render gói Free chặn cổng SMTP 25/465/587 nên
    trên cloud phải dùng đường này; lỗi 4xx (sai key, người gửi chưa xác minh) không thử lại."""
    import httpx

    payload = {"sender": {"name": os.getenv("LIBRARY_NAME", "Thư viện Số TDTU"), "email": sender},
               "to": [{"email": recipient}], "subject": subject, "htmlContent": html}
    headers = {"api-key": api_key, "accept": "application/json"}
    for attempt in range(1, 4):
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(BREVO_URL, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            log.warning("Brevo failed attempt %d/3 template=%s: %s", attempt, template, type(exc).__name__)
            continue
        if response.status_code < 300:
            return True
        log.warning("Brevo rejected template=%s status=%s body=%s", template, response.status_code, response.text[:300])
        if response.status_code < 500:
            return False
    return False


async def send_via_relay(url, secret, recipient, subject, html, template):
    """Gửi qua Google Apps Script (scripts/gmail_relay.gs) chạy dưới Gmail của thư viện: HTTPS cổng 443,
    không cần SMTP. Apps Script trả 302 sang googleusercontent nên phải theo redirect để đọc kết quả."""
    import httpx

    payload = {"secret": secret, "to": recipient, "subject": subject, "html": html,
               "name": os.getenv("LIBRARY_NAME", "Thư viện Số TDTU")}
    for attempt in range(1, 4):
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                response = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            log.warning("Mail relay failed attempt %d/3 template=%s: %s", attempt, template, type(exc).__name__)
            continue
        try:
            result = response.json()
        except ValueError:
            result = {}
        if response.status_code < 300 and result.get("ok") is True:
            return True
        log.warning("Mail relay rejected template=%s status=%s error=%s", template, response.status_code,
                    str(result.get("error") or response.text)[:300])
        if response.status_code < 500 and result.get("retry") is not True:
            return False
    return False


async def send_html(recipient, subject, template, context):
    if not recipient or not recipient.strip():
        log.info("Skip %s: user has no email", template)
        return False
    if not is_deliverable(recipient.strip()):
        log.info("Skip %s: address cannot receive mail (%s)", template, recipient.strip().rsplit("@", 1)[-1])
        return False
    from app.core.config import Settings

    smtp_settings = Settings(_env_ignore_empty=True)
    if smtp_settings.MAIL_RELAY_URL:
        if not smtp_settings.MAIL_RELAY_SECRET:
            log.warning("Email not sent: MAIL_RELAY_URL set but MAIL_RELAY_SECRET missing (%s)", template)
            return False
        html = render_template(template, **context)
        return await send_via_relay(smtp_settings.MAIL_RELAY_URL, smtp_settings.MAIL_RELAY_SECRET,
                                    recipient.strip(), subject, html, template)
    sender = smtp_settings.SMTP_FROM or os.getenv("MAIL_FROM")
    if smtp_settings.BREVO_API_KEY:
        if not sender:
            log.warning("Email not sent: BREVO_API_KEY set but SMTP_FROM (sender) missing (%s)", template)
            return False
        html = render_template(template, **context)
        return await send_via_brevo(smtp_settings.BREVO_API_KEY, sender, recipient.strip(), subject, html, template)
    host = smtp_settings.SMTP_HOST or os.getenv("MAIL_SERVER")
    if not host or not sender:
        log.warning("Email not sent: SMTP_HOST/SMTP_FROM not configured (%s)", template)
        return False
    html = render_template(template, **context)
    from fastapi_mail import ConnectionConfig, FastMail, MessageSchema, MessageType
    cfg = ConnectionConfig(
         MAIL_USERNAME=smtp_settings.SMTP_USER,
         MAIL_PASSWORD=smtp_settings.SMTP_PASSWORD,
         MAIL_FROM=sender,
         MAIL_PORT=smtp_settings.SMTP_PORT,
         MAIL_SERVER=host,
         MAIL_STARTTLS=smtp_settings.SMTP_STARTTLS,
         MAIL_SSL_TLS=smtp_settings.SMTP_SSL,
         USE_CREDENTIALS=bool(smtp_settings.SMTP_USER),
         VALIDATE_CERTS=True
    )
    message = MessageSchema(subject=subject, recipients=[recipient], body=html, subtype=MessageType.html)
    for attempt in range(1, 4):
        try:
            await FastMail(cfg).send_message(message)
            return True
        except Exception:
            log.exception("SMTP failed attempt %d/3 template=%s", attempt, template)
    return False

def send_sync(recipient, subject, template, context):
    import asyncio
    try:
        return asyncio.run(send_html(recipient, subject, template, context))
    except Exception:
        log.exception("Email preparation failed: %s", template)
        return False

def send_receipt(recipient, user_name, loan_id, book_title, author, borrow_date, due_date, loan_code=None):
    context = context_base(user_name)
    context.update(receipt_id=f"BL-{loan_id}", borrow_date=local_date(borrow_date), due_date=local_date(due_date),
        books=[{"title": book_title, "author": author or "", "loan_code": loan_code or f"PM-{loan_id}"}])
    return send_sync(recipient, "Thư viện - Biên lai mượn sách", "receipt.html", context)

def send_reminder(recipient, user_name, book_title, loan_id, due_date):
    context = context_base(user_name)
    context.update(book_title=book_title, loan_code=f"PM-{loan_id}", due_date=local_date(due_date))
    return send_sync(recipient, "Thư viện - Nhắc hạn trả sách", "due_reminder.html", context)

def vnd(amount):
    return f"{int(amount):,}".replace(",", ".") + " VNĐ"


def send_overdue_notice(recipient, user_name, book_title, loan_id, due_date, overdue_days, fine_amount, fine_rate):
    """SRS UC12: cảnh báo ngày đầu tiên phiếu mượn chuyển sang quá hạn."""
    context = context_base(user_name)
    context.update(book_title=book_title, loan_code=f"PM-{loan_id}", due_date=local_date(due_date),
                   overdue_days=overdue_days, fine_amount=vnd(fine_amount), fine_rate=vnd(fine_rate))
    return send_sync(recipient, "Thư viện - Cảnh báo sách quá hạn trả", "overdue_notice.html", context)

def send_hold(recipient, user_name, book_title, hold_id, expires_at):
    context = context_base(user_name)
    context.update(book_title=book_title, hold_code=f"GC-{hold_id}", pickup_deadline=local_date(expires_at),
                   pickup_location=os.getenv("PICKUP_LOCATION", "Quầy mượn trả thư viện"))
    return send_sync(recipient, "Thư viện - Sách đã được giữ cho bạn trong 24 giờ", "hold_notice.html", context)


INCIDENT_LABELS = {"BOOK_LOST": "Mất tài liệu", "BOOK_DAMAGED": "Tài liệu bị hư hỏng"}


def money(amount):
    """'75000.00', Decimal hoặc int -> '75.000 VNĐ' (người gọi truyền nhiều kiểu khác nhau)."""
    from decimal import Decimal, InvalidOperation
    try:
        return vnd(Decimal(str(amount)))
    except (InvalidOperation, ValueError, TypeError):
        return str(amount)


def vn_date(value):
    """date/'2026-11-29' -> '29/11/2026'."""
    from datetime import date
    try:
        value = value if isinstance(value, date) else date.fromisoformat(str(value))
        return value.strftime("%d/%m/%Y")
    except ValueError:
        return str(value)


def vn_slot(slot):
    """'14:00:00-16:00:00' -> '14:00 - 16:00'."""
    parts = [p.strip()[:5] for p in str(slot).split("-")]
    return " – ".join(parts) if len(parts) == 2 else str(slot)


def send_room_booking(recipient, user_name, booking_id, room_name, date, slot):
    context = context_base(user_name)
    context.update(booking_id=booking_id, room_name=room_name, booking_date=vn_date(date), slot=vn_slot(slot),
                   rooms_url=site_url("rooms"))
    return send_sync(recipient, 'Thư viện - Xác nhận đặt phòng', 'room_booking.html', context)

def send_incident_notice(recipient, user_name, incident_id, incident_type, amount):
    context = context_base(user_name)
    context.update(incident_id=incident_id, incident_code=f"BB-{incident_id}",
                   incident_label=INCIDENT_LABELS.get(incident_type, incident_type), amount=money(amount))
    return send_sync(recipient, 'Thư viện - Biên bản mất/hỏng sách', 'incident.html', context)

def send_topup_confirmed(
    recipient,
    user_name,
    transaction_id,
    pay_code,
    amount,
    paid_at,
    balance_after,
):
    context = context_base(user_name)
    context.update(
        transaction_id=transaction_id,
        pay_code=pay_code,
        amount=f"{int(amount):,}".replace(",", ".") + " VNĐ",
        paid_at=local_date(paid_at),
        balance_after=f"{int(balance_after):,}".replace(",", ".") + " VNĐ",
    )
    sent = send_sync(recipient, 'Thư viện - Xác nhận nạp tiền', 'top_up.html', context)
    if sent and recipient:
        from app.core.database import SessionLocal
        from app.models.notification import EmailNotice

        db = SessionLocal()
        try:
            db.add(EmailNotice(event_key=f"topup:{transaction_id}", recipient=recipient))
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Top-up email sent but failed to record notice transaction_id=%s", transaction_id)
        finally:
            db.close()
    return sent

def send_fine_paid(recipient, user_name, amount, balance, payment_method="WALLET"):
    context = context_base(user_name)
    payment_method_label = "Thanh toán bằng tài khoản dịch vụ" if payment_method == "WALLET" \
                           else "Thanh toán trực tiếp tại quầy"
    context.update(
        amount=money(amount),
        balance=money(balance) if payment_method == "WALLET" else None,
        payment_method=payment_method_label,
    )
    return send_sync(recipient, 'Thư viện - Xác nhận trả phạt', 'fine_paid.html', context)

def send_support_reply(recipient, user_name, ticket_id, summary, reply):
    context = context_base(user_name)
    context.update(ticket_id=ticket_id, summary=summary, reply=reply, account_url=site_url('account'))
    return send_sync(recipient, 'Thư viện - Thủ thư đã trả lời yêu cầu của bạn', 'support_reply.html', context)

def send_temporary_password(recipient, user_name, username, temp_password):
    context = context_base(user_name)
    context.update(username=username, temp_password=temp_password, login_url=site_url("login"))
    return send_sync(recipient, 'Thư viện - Thông tin tài khoản tạm thời', 'temporary_password.html', context)
