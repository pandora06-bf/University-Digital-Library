"""Thêm/khôi phục bản AVAILABLE phải promote WAITING → HELD (UC07)."""
from unittest.mock import patch

from app.core.security import hash_password
from app.models.book import Book, BookCopy
from app.models.loan import Waitlist
from app.models.user import Account, User


def _reader(db, user_code):
    account = Account(
        username=f"inv_{user_code.lower()}",
        password=hash_password("Password123@"),
        role="STUDENT",
        is_active=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    user = User(
        account_id=account.id,
        user_code=user_code,
        full_name="Inventory Waitlist",
        email=f"{user_code.lower()}@library.local",
        department="CNTT",
        user_type="STUDENT",
        max_borrow_limit=3,
        max_borrow_days=14,
        is_borrowing_blocked=False,
        total_fines=0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _printed_book(db, *, available_stock=0):
    book = Book(
        title="Sách chờ kho",
        author="Tester",
        publisher="QA",
        publication_year=2026,
        book_type="PRINTED",
        available_stock=available_stock,
    )
    db.add(book)
    db.commit()
    db.refresh(book)
    return book


@patch("app.services.email_notifier.send_hold", return_value=True)
def test_create_available_copy_promotes_first_waiter(mock_send, client, db_session, admin_headers):
    waiter = _reader(db_session, "INV-WL-01")
    book = _printed_book(db_session, available_stock=0)
    db_session.add(
        Waitlist(
            user_code=waiter.user_code,
            book_id=book.id,
            queue_position=1,
            status="WAITING",
        )
    )
    db_session.commit()

    res = client.post(
        f"/api/admin/books/{book.id}/copies",
        json={
            "copy_barcode": "BC-INV-PROMOTE-1",
            "zone": "A",
            "floor": "1",
            "shelf": "1",
            "status": "AVAILABLE",
        },
        headers=admin_headers,
    )
    assert res.status_code == 201, res.text

    held = db_session.query(Waitlist).filter_by(user_code=waiter.user_code).one()
    assert held.status == "HELD"
    assert held.hold_expires_at is not None
    db_session.refresh(book)
    assert book.available_stock == 1
    mock_send.assert_called_once()


@patch("app.services.email_notifier.send_hold", return_value=True)
def test_restore_copy_to_available_promotes_waiter(mock_send, client, db_session, admin_headers):
    waiter = _reader(db_session, "INV-WL-02")
    book = _printed_book(db_session, available_stock=0)
    copy = BookCopy(
        copy_barcode="BC-INV-RESTORE-1",
        book_id=book.id,
        zone="A",
        floor="1",
        shelf="1",
        status="DAMAGED",
    )
    db_session.add(copy)
    db_session.add(
        Waitlist(
            user_code=waiter.user_code,
            book_id=book.id,
            queue_position=1,
            status="WAITING",
        )
    )
    db_session.commit()

    res = client.patch(
        f"/api/admin/copies/{copy.copy_barcode}/condition",
        json={"status": "AVAILABLE"},
        headers=admin_headers,
    )
    assert res.status_code == 200, res.text

    held = db_session.query(Waitlist).filter_by(user_code=waiter.user_code).one()
    assert held.status == "HELD"
    db_session.refresh(book)
    assert book.available_stock == 1
    mock_send.assert_called_once()
