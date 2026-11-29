"""Sprint 4 (Task 4-22): Kiểm thử pytest cho báo mất/hỏng và bồi thường (Incident Service & API)."""
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
import pytest
from fastapi import HTTPException

from app.models.book import Book, BookCopy
from app.models.fine import Fine
from app.models.loan import Incident, Loan
from app.models.user import Account, User
from app.services import incident_service as svc
from app.core.security import create_access_token, hash_password


def _make_admin_headers(db_session):
    account = Account(
        username="admin_incident",
        password=hash_password("AdminPass123@"),
        role="ADMIN",
        is_active=True,
    )
    db_session.add(account)
    db_session.commit()
    db_session.refresh(account)

    user = User(
        account_id=account.id,
        user_code="ADMIN_INC",
        full_name="Thủ thư Test Sự Cố",
        email="admin_inc@library.local",
        department="Thư viện",
        user_type="ADMIN",
        max_borrow_limit=0,
        max_borrow_days=0,
    )
    db_session.add(user)
    db_session.commit()

    token = create_access_token({"sub": str(account.id), "role": "ADMIN"})
    return {"Authorization": f"Bearer {token}"}


def _make_book_with_copy(db_session, price=120_000, barcode="BC-INC-001"):
    book = Book(
        title="Giáo trình An toàn thông tin",
        author="TS. Nguyen Van A",
        publisher="NXB TDTU",
        publication_year=2025,
        price=price,
        book_type="PRINTED",
        available_stock=3,
    )
    db_session.add(book)
    db_session.commit()
    db_session.refresh(book)

    copy = BookCopy(
        copy_barcode=barcode,
        book_id=book.id,
        zone="A",
        floor="2",
        shelf="K1",
        status="AVAILABLE",
    )
    db_session.add(copy)
    db_session.commit()
    db_session.refresh(copy)
    return book, copy


def _make_active_loan(db_session, user_code, book_id, copy_barcode, overdue_days=0):
    now = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).replace(tzinfo=None)
    borrow_date = now - timedelta(days=14 + overdue_days)
    due_date = now - timedelta(days=overdue_days)

    status = "OVERDUE" if overdue_days > 0 else "BORROWED"
    loan = Loan(
        user_code=user_code,
        book_id=book_id,
        copy_barcode=copy_barcode,
        loan_type="PHYSICAL",
        loan_status=status,
        loan_code=f"PM-INC-{copy_barcode}",
        borrow_date=borrow_date,
        due_date=due_date,
    )
    db_session.add(loan)
    db_session.commit()
    db_session.refresh(loan)
    return loan


def test_record_incident_book_lost_with_overdue(db_session, test_account):
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=100_000, barcode="BC-LOST-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=3)

    # 3 ngày quá hạn = 3 * 5,000 = 15,000đ; giá sách = 100,000đ -> tổng phạt = 115,000đ
    result = svc.record_incident(db_session, loan.id, "BOOK_LOST", "Bị mất sách trong giờ thực hành")
    db_session.commit()

    assert result["type"] == "BOOK_LOST"
    assert Decimal(result["penalty_amount"]) == Decimal("115000")
    assert result["loan_status"] == "LOST"

    db_session.refresh(loan)
    db_session.refresh(copy)
    db_session.refresh(user)

    assert loan.loan_status == "LOST"
    assert loan.return_date is not None
    assert copy.status == "LOST"
    assert user.is_borrowing_blocked is True
    assert Decimal(user.total_fines) == Decimal("115000")

    fine = db_session.query(Fine).filter_by(loan_id=loan.id).first()
    assert fine is not None
    assert fine.payment_status == "UNPAID"
    assert Decimal(fine.total_amount) == Decimal("115000")


def test_record_incident_book_damaged_in_time(db_session, test_account):
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=80_000, barcode="BC-DMG-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=0)

    result = svc.record_incident(db_session, loan.id, "BOOK_DAMAGED", "Rách 5 trang và ướt bìa")
    db_session.commit()

    assert result["type"] == "BOOK_DAMAGED"
    assert Decimal(result["penalty_amount"]) == Decimal("80000")
    assert result["loan_status"] == "RETURNED"

    db_session.refresh(copy)
    assert copy.status == "RETIRED"
    assert copy.damage_notes == "Rách 5 trang và ướt bìa"


def test_record_incident_book_zero_price_requires_manual_penalty(db_session, test_account):
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=0, barcode="BC-ZERO-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=0)

    # Thiếu manual penalty -> 422
    with pytest.raises(HTTPException) as exc:
        svc.record_incident(db_session, loan.id, "BOOK_LOST", "Mất sách không giá bìa")
    assert exc.value.status_code == 422
    assert "Sách thiếu giá bìa" in exc.value.detail

    # Nhập manual penalty hợp lệ -> thành công
    res = svc.record_incident(
        db_session,
        loan.id,
        "BOOK_LOST",
        "Mất sách không giá bìa",
        manual_penalty=Decimal("95000"),
        manual_reason="Bồi thường theo thỏa thuận hội đồng thư viện",
    )
    db_session.commit()
    assert Decimal(res["penalty_amount"]) == Decimal("95000")


def test_record_incident_invalid_state_and_duplicates(db_session, test_account):
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=50_000, barcode="BC-ERR-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=0)

    # Sai loại sự cố -> 422
    with pytest.raises(HTTPException) as exc:
        svc.record_incident(db_session, loan.id, "INVALID_TYPE", "Không hợp lệ")
    assert exc.value.status_code == 422

    # Lập sự cố lần đầu thành công
    svc.record_incident(db_session, loan.id, "BOOK_LOST", "Mất sách")
    db_session.commit()

    # Lập trùng sự cố cho cùng phiếu mượn -> 409
    with pytest.raises(HTTPException) as exc2:
        svc.record_incident(db_session, loan.id, "BOOK_LOST", "Mất lại lần 2")
    assert exc2.value.status_code == 409


def test_admin_incident_router_endpoints(client, db_session, test_account):
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=150_000, barcode="BC-ROUTER-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=1)
    admin_headers = _make_admin_headers(db_session)

    # Gọi POST /api/admin/loans/incident
    payload = {
        "loan_id": loan.id,
        "incident_type": "BOOK_LOST",
        "description": "Bạn đọc báo mất sách tại quầy",
    }
    r = client.post("/api/admin/loans/incident", json=payload, headers=admin_headers)
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["type"] == "BOOK_LOST"
    # 1 ngày quá hạn (5k) + 150k giá bìa = 155k
    assert Decimal(data["penalty_amount"]) == Decimal("155000")

    # Gọi GET /api/admin/incidents
    r_list = client.get("/api/admin/incidents", headers=admin_headers)
    assert r_list.status_code == 200
    res_json = r_list.json()
    assert len(res_json["data"]) >= 1
    assert res_json["data"][0]["user_code"] == user.user_code


def test_record_incident_book_damaged_with_overdue(db_session, test_account):
    """Báo hỏng sách (BOOK_DAMAGED) khi phiếu mượn đã quá hạn 2 ngày:
    tiền phạt = 100% giá bìa + 2 * 5,000đ phạt quá hạn; loan chuyển RETURNED, bản sao RETIRED, khóa mượn.
    """
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=90_000, barcode="BC-DMG-OVERDUE-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=2)

    result = svc.record_incident(db_session, loan.id, "BOOK_DAMAGED", "Gãy gáy và rách bìa sau khi mượn quá hạn")
    db_session.commit()

    assert result["type"] == "BOOK_DAMAGED"
    assert Decimal(result["penalty_amount"]) == Decimal("100000")  # 90,000 + 2 * 5,000
    assert result["loan_status"] == "RETURNED"

    db_session.refresh(copy)
    db_session.refresh(user)
    assert copy.status == "RETIRED"
    assert user.is_borrowing_blocked is True
    assert Decimal(user.total_fines) == Decimal("100000")


def test_record_incident_with_existing_unpaid_fine_does_not_double_charge_overdue(db_session, test_account):
    """Khi phiếu quá hạn 4 ngày đã được JOB-01 tạo bản ghi Fine UNPAID (20,000đ) trước đó,
    lập biên bản BOOK_LOST (giá sách 100,000đ) chỉ cộng thêm phần giá bìa 100,000đ vào cùng bản ghi Fine
    (tổng Fine = 120,000đ), tuyệt đối không tính trùng 2 lần tiền phạt quá hạn 20,000đ.
    """
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=100_000, barcode="BC-EXISTING-FINE-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=4)

    # Giả lập JOB-01 đã ghi nhận 4 ngày quá hạn = 20,000đ trước đó
    existing_fine = Fine(
        loan_id=loan.id,
        user_code=user.user_code,
        overdue_days=4,
        fine_rate=Decimal("5000"),
        total_amount=Decimal("20000"),
        payment_status="UNPAID",
    )
    db_session.add(existing_fine)
    user.total_fines = Decimal("20000")
    db_session.commit()

    result = svc.record_incident(db_session, loan.id, "BOOK_LOST", "Mất sách sau khi đã có phiếu phạt JOB-01")
    db_session.commit()

    # Phần cộng thêm chỉ là 100,000đ (vì 20,000đ quá hạn đã nằm trong existing_fine)
    assert Decimal(result["penalty_amount"]) == Decimal("100000")
    db_session.refresh(existing_fine)
    db_session.refresh(user)
    assert Decimal(existing_fine.total_amount) == Decimal("120000")
    assert Decimal(user.total_fines) == Decimal("120000")
    assert db_session.query(Fine).filter_by(loan_id=loan.id).count() == 1


def test_record_incident_rejects_when_existing_fine_already_paid_409(db_session, test_account):
    """Nếu phiếu mượn đã có bản ghi Fine ở trạng thái PAID thì chặn 409 để đối soát trước khi lập sự cố."""
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=100_000, barcode="BC-PAID-FINE-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=2)

    paid_fine = Fine(
        loan_id=loan.id,
        user_code=user.user_code,
        overdue_days=2,
        fine_rate=Decimal("5000"),
        total_amount=Decimal("10000"),
        payment_status="PAID",
    )
    db_session.add(paid_fine)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        svc.record_incident(db_session, loan.id, "BOOK_LOST", "Báo mất khi phạt cũ đã PAID")
    assert exc.value.status_code == 409
    assert "đã thanh toán" in exc.value.detail


def test_record_incident_not_found_returned_loan_and_missing_barcode_validation(db_session, test_account):
    """Kiểm tra các trường hợp biên:
      - loan_id không tồn tại -> 404
      - Phiếu đã RETURNED -> 409
      - Phiếu không gắn copy_barcode (ví dụ eBook) -> 409
    """
    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=80_000, barcode="BC-EDGE-01")

    # 1. Loan không tồn tại -> 404
    with pytest.raises(HTTPException) as exc_404:
        svc.record_incident(db_session, 999999, "BOOK_LOST", "Không tồn tại")
    assert exc_404.value.status_code == 404

    # 2. Phiếu đã trả (RETURNED) -> 409
    returned_loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=0)
    returned_loan.loan_status = "RETURNED"
    returned_loan.return_date = datetime.utcnow()
    db_session.commit()
    with pytest.raises(HTTPException) as exc_ret:
        svc.record_incident(db_session, returned_loan.id, "BOOK_LOST", "Phiếu đã trả")
    assert exc_ret.value.status_code == 409

    # 3. Phiếu không gắn copy_barcode -> 409
    no_barcode_loan = Loan(
        user_code=user.user_code,
        book_id=book.id,
        copy_barcode=None,
        loan_type="EBOOK",
        loan_status="BORROWED",
        loan_code="PM-NO-BC-01",
        borrow_date=datetime.utcnow() - timedelta(days=2),
        due_date=datetime.utcnow() + timedelta(days=5),
    )
    db_session.add(no_barcode_loan)
    db_session.commit()
    with pytest.raises(HTTPException) as exc_nobc:
        svc.record_incident(db_session, no_barcode_loan.id, "BOOK_LOST", "Không có barcode")
    assert exc_nobc.value.status_code == 409


def test_admin_incident_endpoints_reject_student_and_unauthenticated(client, auth_headers):
    """Phân quyền API sự cố: Bạn đọc thường (STUDENT) gọi bị chặn 403, không đăng nhập bị chặn 401."""
    payload = {"loan_id": 1, "incident_type": "BOOK_LOST", "description": "Test phân quyền"}
    assert client.post("/api/admin/loans/incident", json=payload).status_code == 401
    assert client.get("/api/admin/incidents").status_code == 401
    assert client.post("/api/admin/loans/incident", json=payload, headers=auth_headers).status_code == 403
    assert client.get("/api/admin/incidents", headers=auth_headers).status_code == 403


def test_incident_debt_paid_by_wallet_unlocks_borrowing(client, auth_headers, db_session, test_account):
    """Luồng tích hợp: Sau khi bị lập biên bản mất sách (tài khoản bị khóa + phát sinh nợ bồi thường),
    bạn đọc nạp ví và thanh toán qua POST /api/fines/pay-by-wallet -> xóa hết nợ và mở khóa quyền mượn.
    """
    from app.services import wallet_service as ws

    user = db_session.query(User).filter_by(account_id=test_account.id).first()
    book, copy = _make_book_with_copy(db_session, price=75_000, barcode="BC-PAY-INC-01")
    loan = _make_active_loan(db_session, user.user_code, book.id, copy.copy_barcode, overdue_days=0)

    svc.record_incident(db_session, loan.id, "BOOK_LOST", "Làm mất sách, thanh toán qua ví")
    ws.credit(db_session, user.user_code, 100_000, "TOPUP")
    db_session.commit()

    r_pay = client.post("/api/fines/pay-by-wallet", headers=auth_headers)
    assert r_pay.status_code == 200, r_pay.text
    assert r_pay.json()["amount_paid"] == 75_000
    assert r_pay.json()["balance_after"] == 25_000
    assert r_pay.json()["is_borrowing_blocked"] is False

    db_session.refresh(user)
    assert Decimal(user.total_fines) == Decimal("0")
    assert user.is_borrowing_blocked is False


