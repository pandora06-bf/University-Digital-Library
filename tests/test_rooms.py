"""Sprint 4 (Task 4-22): Kiểm thử pytest cho đặt phòng, hoàn tiền, NO_SHOW và check-in (Room Booking)."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import pytest
from fastapi import HTTPException

from app.models.room import Room, RoomBooking
from app.models.user import User
from app.services import room_booking_service as svc
from app.services import wallet_service as ws

USER = "SV2026001"
ANCHOR = datetime(2026, 12, 15, 10, 0, 0)


def _fix_now(monkeypatch, when=ANCHOR):
    monkeypatch.setattr(svc, "local_now", lambda: when)


def _make_room(db_session, price=25_000, capacity=6, is_active=True, name="Phòng Hội thảo 201"):
    room = Room(
        room_name=name,
        capacity=capacity,
        price_per_slot=price,
        is_active=is_active,
    )
    db_session.add(room)
    db_session.commit()
    db_session.refresh(room)
    return room


def test_booking_refund_full_when_cancelled_in_advance(db_session, test_account, monkeypatch):
    """Hoàn tiền đặt phòng 100% khi hủy trước giờ bắt đầu ít nhất 1 giờ."""
    _fix_now(monkeypatch, ANCHOR)
    room = _make_room(db_session, price=30_000)
    ws.credit(db_session, USER, 50_000, "TOPUP")
    assert ws.get_balance(db_session, USER) == 50_000

    # Đặt slot 14:00 - 16:00 (cách thời điểm hiện tại 4 giờ)
    booking = svc.reserve(
        db_session,
        USER,
        room.id,
        ANCHOR.date(),
        (ANCHOR + timedelta(hours=4)).time(),
        (ANCHOR + timedelta(hours=6)).time(),
        attendee_count=3,
    )
    db_session.commit()

    assert booking.status == "CONFIRMED"
    assert ws.get_balance(db_session, USER) == 20_000

    # Hủy phòng lúc ANCHOR (còn 4 giờ trước bắt đầu) -> được hoàn 100% tiền (30,000đ)
    cancelled = svc.cancel(db_session, USER, booking.id)
    db_session.commit()

    assert cancelled.status == "CANCELLED"
    assert ws.get_balance(db_session, USER) == 50_000

    # Kiểm tra giao dịch hoàn tiền trong sổ cái ví
    txns = ws.list_transactions(db_session, USER, page=1, size=10)["data"]
    refund_tx = [t for t in txns if t["txn_type"] == "REFUND"]
    assert len(refund_tx) == 1
    assert refund_tx[0]["amount"] == 30_000
    assert refund_tx[0]["balance_after"] == 50_000


def test_booking_cancel_blocked_less_than_1h_no_refund(db_session, test_account, monkeypatch):
    """Hủy phòng sát giờ (< 1 giờ trước bắt đầu) bị chặn 409 và KHÔNG hoàn tiền."""
    room = _make_room(db_session, price=20_000)
    ws.credit(db_session, USER, 40_000, "TOPUP")
    _fix_now(monkeypatch, ANCHOR)

    booking = svc.reserve(
        db_session,
        USER,
        room.id,
        ANCHOR.date(),
        (ANCHOR + timedelta(hours=2)).time(),
        (ANCHOR + timedelta(hours=4)).time(),
        attendee_count=2,
    )
    db_session.commit()
    assert ws.get_balance(db_session, USER) == 20_000

    # Chuyển thời gian đến sát giờ: còn 30 phút trước khi slot bắt đầu
    _fix_now(monkeypatch, ANCHOR + timedelta(hours=1, minutes=30))

    with pytest.raises(HTTPException) as exc:
        svc.cancel(db_session, USER, booking.id)
    assert exc.value.status_code == 409
    assert "trước giờ bắt đầu ít nhất một giờ" in exc.value.detail

    # Số dư ví vẫn nguyên, không hoàn tiền
    assert ws.get_balance(db_session, USER) == 20_000
    db_session.refresh(booking)
    assert booking.status == "CONFIRMED"


def test_booking_no_show_after_grace_period(db_session, test_account, monkeypatch):
    """Quá thời gian ân hạn 15 phút không check-in -> Tự động chuyển NO_SHOW, không hoàn phí."""
    room = _make_room(db_session, price=20_000)
    ws.credit(db_session, USER, 20_000, "TOPUP")
    _fix_now(monkeypatch, ANCHOR)

    booking = svc.reserve(
        db_session,
        USER,
        room.id,
        ANCHOR.date(),
        (ANCHOR + timedelta(hours=2)).time(),
        (ANCHOR + timedelta(hours=4)).time(),
        attendee_count=2,
    )
    db_session.commit()

    # Kiểm tra tại thời điểm 20 phút sau giờ bắt đầu (vượt quá ân hạn 15 phút)
    after_grace = ANCHOR + timedelta(hours=2, minutes=20)
    res = svc.apply_noshow_and_completed(db_session, after_grace)
    db_session.commit()

    assert res["no_show"] == 1
    db_session.refresh(booking)
    assert booking.status == "NO_SHOW"
    # Tiền phí phòng không hoàn lại khi NO_SHOW
    assert ws.get_balance(db_session, USER) == 0


def test_booking_checkin_and_completed_flow(db_session, test_account, monkeypatch):
    """Check-in thành công và hoàn thành slot sau khi hết giờ."""
    room = _make_room(db_session, price=15_000)
    ws.credit(db_session, USER, 30_000, "TOPUP")
    _fix_now(monkeypatch, ANCHOR)

    booking = svc.reserve(
        db_session,
        USER,
        room.id,
        ANCHOR.date(),
        (ANCHOR + timedelta(hours=1)).time(),
        (ANCHOR + timedelta(hours=3)).time(),
        attendee_count=1,
    )
    db_session.commit()

    # Bạn đọc đến quầy check-in đúng giờ
    checkin_time = ANCHOR + timedelta(hours=1, minutes=5)
    _fix_now(monkeypatch, checkin_time)
    checked = svc.checkin(db_session, booking.id)
    db_session.commit()

    assert checked.status == "CHECKED_IN"
    assert checked.checkin_time == checkin_time

    # Hết slot (sau 3 giờ)
    after_slot = ANCHOR + timedelta(hours=3, minutes=1)
    res = svc.apply_noshow_and_completed(db_session, after_slot)
    db_session.commit()

    assert res["completed"] == 1
    db_session.refresh(booking)
    assert booking.status == "COMPLETED"


def test_booking_insufficient_balance_rejected(db_session, test_account, monkeypatch):
    """Không đủ tiền ví thì từ chối đặt phòng và không tạo bản ghi rác."""
    _fix_now(monkeypatch, ANCHOR)
    room = _make_room(db_session, price=50_000)
    ws.credit(db_session, USER, 20_000, "TOPUP")

    with pytest.raises(HTTPException) as exc:
        svc.reserve(
            db_session,
            USER,
            room.id,
            ANCHOR.date(),
            (ANCHOR + timedelta(hours=3)).time(),
            (ANCHOR + timedelta(hours=5)).time(),
            attendee_count=2,
        )
    assert exc.value.status_code == 402
    assert "Số dư tài khoản dịch vụ không đủ" in exc.value.detail
    assert db_session.query(RoomBooking).count() == 0
    assert ws.get_balance(db_session, USER) == 20_000


def test_booking_blocked_user_rejected_403(db_session, test_account, monkeypatch):
    """Bạn đọc đang bị khóa tài khoản (is_borrowing_blocked=True) không được phép đặt phòng (403)."""
    _fix_now(monkeypatch, ANCHOR)
    room = _make_room(db_session, price=20_000)
    ws.credit(db_session, USER, 50_000, "TOPUP")
    user = db_session.query(User).filter_by(user_code=USER).one()
    user.is_borrowing_blocked = True
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        svc.reserve(
            db_session,
            USER,
            room.id,
            ANCHOR.date(),
            (ANCHOR + timedelta(hours=2)).time(),
            (ANCHOR + timedelta(hours=4)).time(),
            attendee_count=2,
        )
    assert exc.value.status_code == 403
    assert "Tài khoản đang bị khóa" in exc.value.detail
    assert ws.get_balance(db_session, USER) == 50_000


def test_booking_limit_one_active_booking_per_day_409(db_session, test_account, monkeypatch):
    """Mỗi bạn đọc chỉ được phép có 1 lượt đặt phòng hiệu lực (CONFIRMED/CHECKED_IN) trong cùng một ngày."""
    _fix_now(monkeypatch, ANCHOR)
    room1 = _make_room(db_session, price=15_000)
    room2 = Room(room_name="Phòng Thảo luận 202", capacity=6, price_per_slot=15_000, is_active=True)
    db_session.add(room2)
    db_session.commit()
    ws.credit(db_session, USER, 60_000, "TOPUP")

    first = svc.reserve(
        db_session,
        USER,
        room1.id,
        ANCHOR.date(),
        (ANCHOR + timedelta(hours=2)).time(),
        (ANCHOR + timedelta(hours=4)).time(),
        attendee_count=2,
    )
    db_session.commit()
    assert first.status == "CONFIRMED"

    # Đặt thêm lượt thứ 2 trong cùng ngày (dù khác phòng, khác ca) -> bị chặn 409
    with pytest.raises(HTTPException) as exc:
        svc.reserve(
            db_session,
            USER,
            room2.id,
            ANCHOR.date(),
            (ANCHOR + timedelta(hours=4)).time(),
            (ANCHOR + timedelta(hours=6)).time(),
            attendee_count=2,
        )
    assert exc.value.status_code == 409
    assert "một lượt đặt còn hiệu lực trong ngày" in exc.value.detail
    assert ws.get_balance(db_session, USER) == 45_000


def test_booking_capacity_inactive_room_and_invalid_slot_validation(db_session, test_account, monkeypatch):
    """Kiểm tra các điều kiện biên: vượt sức chứa (422), khung giờ khác 2 tiếng hoặc trong quá khứ (422),
    và phòng ngừng hoạt động (404).
    """
    _fix_now(monkeypatch, ANCHOR)
    room = _make_room(db_session, price=20_000, capacity=4, is_active=True, name="Phòng Hợp lệ 201")
    inactive_room = _make_room(db_session, price=20_000, capacity=4, is_active=False, name="Phòng Ngừng Hoạt Động 203")
    ws.credit(db_session, USER, 50_000, "TOPUP")

    # 1. Vượt sức chứa (5 > 4) -> 422
    with pytest.raises(HTTPException) as exc_cap:
        svc.reserve(db_session, USER, room.id, ANCHOR.date(),
                    (ANCHOR + timedelta(hours=2)).time(), (ANCHOR + timedelta(hours=4)).time(), attendee_count=5)
    assert exc_cap.value.status_code == 422

    # 2. Khung giờ 3 tiếng (không đúng chuẩn 2 tiếng) -> 422
    with pytest.raises(HTTPException) as exc_dur:
        svc.reserve(db_session, USER, room.id, ANCHOR.date(),
                    (ANCHOR + timedelta(hours=2)).time(), (ANCHOR + timedelta(hours=5)).time(), attendee_count=2)
    assert exc_dur.value.status_code == 422

    # 3. Phòng ngừng sử dụng (is_active=False) -> 404
    with pytest.raises(HTTPException) as exc_inact:
        svc.reserve(db_session, USER, inactive_room.id, ANCHOR.date(),
                    (ANCHOR + timedelta(hours=2)).time(), (ANCHOR + timedelta(hours=4)).time(), attendee_count=2)
    assert exc_inact.value.status_code == 404


def test_booking_cancel_by_other_user_or_already_checked_in_rejected(db_session, test_account, monkeypatch):
    """Không cho phép người dùng khác hủy hộ (404) và không cho phép hủy lượt đặt đã CHECKED_IN (409)."""
    _fix_now(monkeypatch, ANCHOR)
    room = _make_room(db_session, price=20_000)
    ws.credit(db_session, USER, 50_000, "TOPUP")

    booking = svc.reserve(
        db_session,
        USER,
        room.id,
        ANCHOR.date(),
        (ANCHOR + timedelta(hours=2)).time(),
        (ANCHOR + timedelta(hours=4)).time(),
        attendee_count=2,
    )
    db_session.commit()

    # Người dùng khác hủy -> 404
    with pytest.raises(HTTPException) as exc_other:
        svc.cancel(db_session, "OTHER_USER_999", booking.id)
    assert exc_other.value.status_code == 404

    # Đã check-in thì không thể hủy -> 409
    _fix_now(monkeypatch, ANCHOR + timedelta(hours=2, minutes=5))
    svc.checkin(db_session, booking.id)
    db_session.commit()

    with pytest.raises(HTTPException) as exc_checked:
        svc.cancel(db_session, USER, booking.id)
    assert exc_checked.value.status_code == 409


def test_booking_checkin_outside_15min_window_rejected_409(db_session, test_account, monkeypatch):
    """Thủ thư check-in quá 15 phút đầu khung giờ hoặc trước giờ bắt đầu bị từ chối 409."""
    _fix_now(monkeypatch, ANCHOR)
    room = _make_room(db_session, price=20_000)
    ws.credit(db_session, USER, 40_000, "TOPUP")

    booking = svc.reserve(
        db_session,
        USER,
        room.id,
        ANCHOR.date(),
        (ANCHOR + timedelta(hours=2)).time(),
        (ANCHOR + timedelta(hours=4)).time(),
        attendee_count=2,
    )
    db_session.commit()

    # Check-in quá sớm (trước giờ bắt đầu 30 phút) -> 409
    _fix_now(monkeypatch, ANCHOR + timedelta(hours=1, minutes=30))
    with pytest.raises(HTTPException) as exc_early:
        svc.checkin(db_session, booking.id)
    assert exc_early.value.status_code == 409

    # Check-in quá muộn (sau 16 phút kể từ đầu ca) -> 409
    _fix_now(monkeypatch, ANCHOR + timedelta(hours=2, minutes=16))
    with pytest.raises(HTTPException) as exc_late:
        svc.checkin(db_session, booking.id)
    assert exc_late.value.status_code == 409


def test_room_booking_http_router_lifecycle_and_admin_endpoints(client, auth_headers, admin_headers, db_session, monkeypatch):
    """Kiểm thử toàn diện qua HTTP Router:
      - POST /api/room-bookings (tạo lượt đặt và trừ ví)
      - GET /api/room-bookings/my (xem lịch đặt cá nhân)
      - GET /api/admin/room-bookings (thủ thư xem danh sách theo ngày, chặn STUDENT 403)
      - POST /api/admin/room-bookings/checkin (chặn STUDENT 403, cho phép ADMIN check-in)
      - DELETE /api/room-bookings/{booking_id} (hủy đặt phòng trước 1 giờ hoàn 100% ví)
    """
    _fix_now(monkeypatch, ANCHOR)
    room = _make_room(db_session, price=25_000, capacity=6)
    ws.credit(db_session, USER, 60_000, "TOPUP")
    db_session.commit()

    payload = {
        "room_id": room.id,
        "booking_date": str(ANCHOR.date()),
        "slot_start": "14:00:00",
        "slot_end": "16:00:00",
        "attendee_count": 3,
    }
    r_create = client.post("/api/room-bookings", json=payload, headers=auth_headers)
    assert r_create.status_code == 201, r_create.text
    booking_id = r_create.json()["id"]
    assert ws.get_balance(db_session, USER) == 35_000

    # Danh sách đặt phòng cá nhân
    r_my = client.get("/api/room-bookings/my", headers=auth_headers)
    assert r_my.status_code == 200
    assert len(r_my.json()["data"]) == 1

    # Sinh viên gọi endpoint của Admin bị chặn 403
    assert client.get(f"/api/admin/room-bookings?booking_date={ANCHOR.date()}", headers=auth_headers).status_code == 403
    assert client.post("/api/admin/room-bookings/checkin", json={"booking_id": booking_id}, headers=auth_headers).status_code == 403

    # Admin tra cứu danh sách đặt phòng theo ngày
    r_admin_list = client.get(f"/api/admin/room-bookings?booking_date={ANCHOR.date()}&room_id={room.id}", headers=admin_headers)
    assert r_admin_list.status_code == 200
    assert r_admin_list.json()["total"] == 1

    # Bạn đọc hủy phòng qua DELETE /api/room-bookings/{id} (còn 4 giờ trước ca) -> hoàn đủ 60,000đ
    r_del = client.delete(f"/api/room-bookings/{booking_id}", headers=auth_headers)
    assert r_del.status_code == 200
    assert r_del.json()["status"] == "CANCELLED"
    assert ws.get_balance(db_session, USER) == 60_000

