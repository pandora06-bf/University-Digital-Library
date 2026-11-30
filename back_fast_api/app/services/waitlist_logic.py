"""Waitlist 3-04.a: serialize queue operations by locking the book row.

The caller owns the transaction. All queue mutations occur in this transaction;
notification delivery is intentionally deferred until after commit.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from fastapi import HTTPException
from app.models.book import Book
from app.models.loan import Loan, Waitlist
from app.models.user import User
from app.services.loan_states import ACTIVE_LOAN_STATUSES, borrow_limit_error

WAITING = "WAITING"
HELD = "HELD"
ACTIVE = (WAITING, HELD)
HOLD_PERIOD = timedelta(hours=24)  # Nhóm chốt giữ chỗ hàng đợi 24 giờ (SRS BR-08 ghi 48 giờ, cần cập nhật tài liệu)


def utc_now():
    # DB schema currently uses TIMESTAMP WITHOUT TIME ZONE, always store UTC-naive.
    return datetime.utcnow()


def lock_book(db: Session, book_id: int) -> Book:
    book = db.execute(select(Book).where(Book.id == book_id).with_for_update()).scalar_one_or_none()
    if book is None:
        raise HTTPException(404, "Không tìm thấy sách")
    return book


def check_eligible(db: Session, user: User, book_id: int, exclude_waitlist_id=None):
    if user.is_borrowing_blocked or Decimal(user.total_fines or 0) > 0 or not user.account.is_active:
        raise HTTPException(403, "Tài khoản bị khóa hoặc còn nợ phạt")
    active_loans = db.scalar(select(func.count(Loan.id)).where(
        Loan.user_code == user.user_code,
        Loan.loan_status.in_(ACTIVE_LOAN_STATUSES),
    )) or 0
    if active_loans >= user.max_borrow_limit:
        raise borrow_limit_error(active_loans, user.max_borrow_limit)
    if db.scalar(select(Loan.id).where(Loan.user_code == user.user_code,
                      Loan.book_id == book_id, Loan.loan_status.in_(ACTIVE_LOAN_STATUSES)).limit(1)):
        raise HTTPException(409, "Bạn đang có phiếu mượn sách này")
    stmt = select(Waitlist.id).where(Waitlist.user_code == user.user_code,
                                  Waitlist.book_id == book_id, Waitlist.status.in_(ACTIVE))
    if exclude_waitlist_id is not None:
        stmt = stmt.where(Waitlist.id != exclude_waitlist_id)
    if db.scalar(stmt.limit(1)):
        raise HTTPException(409, "Bạn đã đặt trước sách này")


def compact_queue(db: Session, book_id: int):
    rows = db.scalars(select(Waitlist).where(Waitlist.book_id == book_id,
                         Waitlist.status.in_(ACTIVE)).order_by(Waitlist.queue_position, Waitlist.created_at, Waitlist.id)).all()
    for index, item in enumerate(rows, start=1):
        item.queue_position = index
    db.flush()
    return rows


def active_holds(db: Session, book_id: int, now: datetime):
    """Lượt giữ chỗ còn hạn của một đầu sách; mỗi lượt chiếm một bản trong available_stock."""
    return list(db.scalars(select(Waitlist).where(
        Waitlist.book_id == book_id, Waitlist.status == HELD, Waitlist.hold_expires_at > now,
    ).order_by(Waitlist.queue_position, Waitlist.id)).all())


def enqueue(db: Session, book_id: int, user: User) -> Waitlist:
    book = lock_book(db, book_id)
    # Còn bản chưa bị ai giữ thì mượn luôn, không cần xếp hàng
    if book.available_stock > len(active_holds(db, book_id, utc_now())):
        raise HTTPException(409, "Sách vẫn còn bản có thể mượn, không thể đặt trước")
    check_eligible(db, user, book_id)
    rows = compact_queue(db, book_id)
    item = Waitlist(user_code=user.user_code, book_id=book_id,
                    queue_position=len(rows) + 1, status=WAITING)
    db.add(item)
    db.flush()
    return item


def remove(db: Session, item: Waitlist):
    book_id = item.book_id
    db.delete(item)
    db.flush()
    compact_queue(db, book_id)


def promote_waitlist(db: Session, book_id: int, now=None):
    """Promote one WAITING entry to HELD when free stock remains.

    Call after available_stock increases (check-in, add/restore copy) within the
    caller transaction. Returns the newly HELD row for post-commit notification.
    A held copy is reserved logically by subtracting HELD count from available_stock.
    """
    now = now or utc_now()
    book = lock_book(db, book_id)
    rows = compact_queue(db, book_id)
    held = [r for r in rows if r.status == HELD]
    if len(held) >= book.available_stock:
        return None
    for item in rows:
        if item.status != WAITING:
            continue
        user = db.get(User, item.user_code)
        try:
            if user is None:
                raise HTTPException(404, "Người dùng không tồn tại")
            check_eligible(db, user, book_id, exclude_waitlist_id=item.id)
        except HTTPException:
            db.delete(item)
            db.flush()
            compact_queue(db, book_id)
            continue
        item.status = HELD
        item.hold_expires_at = now + HOLD_PERIOD
        db.flush()
        return item
    return None


def promote_until_full(db: Session, book_id: int, now=None):
    """Promote WAITING → HELD until stock is fully reserved or the queue is empty.

    Returns newly HELD rows (still attached to the session; caller commits).
    """
    now = now or utc_now()
    promoted = []
    while True:
        item = promote_waitlist(db, book_id, now)
        if item is None:
            break
        promoted.append(item)
    return promoted


def expire_holds(db: Session, now=None):
    """JOB-04 core: expire held rows and promote next eligible entries.

    Called by scheduler in a DB session; commits per book to isolate failures.
    """
    now = now or utc_now()
    ids = db.scalars(select(Waitlist.book_id).where(Waitlist.status == HELD).distinct()).all()
    promoted = []
    expired = 0
    for book_id in ids:
        try:
            lock_book(db, book_id)
            candidates = db.scalars(select(Waitlist).where(Waitlist.book_id == book_id, Waitlist.status == HELD)).all()
            for item in candidates:
                user = db.get(User, item.user_code)
                invalid = user is None
                if not invalid:
                    try:
                        check_eligible(db, user, book_id, exclude_waitlist_id=item.id)
                    except HTTPException:
                        invalid = True
                if invalid or (item.hold_expires_at is not None and item.hold_expires_at <= now):
                    db.delete(item)
                    expired += 1
            db.flush()
            compact_queue(db, book_id)
            for item in promote_until_full(db, book_id, now):
                promoted.append((item.id, item.user_code, item.book_id, item.hold_expires_at))
            db.commit()
        except Exception:
            db.rollback()
            raise
    return {"expired": expired, "promoted": promoted}
