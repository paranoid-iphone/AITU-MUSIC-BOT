from datetime import datetime, time

import pytest
from sqlalchemy import select

from app.db.models import AuditLog, Booking, ScheduleChange
from app.services import bookings
from tests.test_webapp import NOW, client, tg

CLOSURE = "/webapp/api/priority/closure"
DAY = "2026-10-14"


def closure_body(start="16:00", end="17:00"):
    return {"booking_date": DAY, "start_time": start, "end_time": end, "title": "Ремонт <зала>"}


@pytest.mark.parametrize(("bounds", "remaining", "returned"), [
    (("15:00", "18:00"), [], 180),
    (("14:30", "15:30"), ["15:30–18:00"], 30),
    (("17:30", "18:30"), ["15:00–17:30"], 30),
    (("16:00", "17:00"), ["15:00–16:00", "17:00–18:00"], 60),
])
async def test_closure_rehearsal_outcomes(client, session, make_user, make_band, freeze_now, published, bounds, remaining, returned):
    freeze_now(NOW)
    creator = await make_user(language="en")
    band = await make_band(creator, "Rockers")
    admin = await make_user(role="admin")
    rehearsal = await bookings.create_booking(
        session, creator.telegram_id, band.id, NOW.date(), time(15), time(18), "concert", "Song & name",
    )
    rehearsal.reminded_evening_at = NOW
    await session.commit()
    body = closure_body(*bounds)
    headers = tg(admin.telegram_id)
    published.clear()
    preview = await client.post(f"{CLOSURE}/preview", json=body, headers=headers)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    row, = plan["bookings"]
    assert row["remaining"] == remaining
    assert row["returned_minutes"] == returned
    notice, = row["notifications"]
    assert notice["text"].startswith("Room unavailable: 2026-10-14 15:00–18:00")
    assert "Rockers" in notice["text"] and "Song & name" in notice["text"] and body["title"] in notice["text"]
    assert published == []
    assert await bookings.get_band_booked_minutes_in_window(session, band.id, NOW) == 180

    commit_body = {**body, "token": plan["token"]}
    result = await client.post(CLOSURE, json=commit_body, headers=headers)
    assert result.status_code == 200, result.text
    closure_id = result.json()["booking"]["id"]
    assert [event for event in published if event["type"] == "notify"] == [
        {"type": "notify", "telegram_id": creator.telegram_id, "text": notice["text"]}
    ]
    assert any(event["type"] == "schedule_changed" for event in published)

    fragments = (await session.scalars(
        select(Booking).where(Booking.band_id == band.id, Booking.status == "confirmed").order_by(Booking.start_time)
    )).all()
    assert [f"{item.start_time:%H:%M}–{item.end_time:%H:%M}" for item in fragments] == remaining
    if fragments:
        assert fragments[0].id == rehearsal.id
        expected_mark = NOW if fragments[0].start_time == time(15) else None
        assert fragments[0].reminded_evening_at == expected_mark
    else:
        assert rehearsal.status == "cancelled" and rehearsal.cancel_reason == body["title"]
        assert rehearsal.cancelled_by_id == admin.id
    for item in fragments:
        assert (item.created_by_id, item.purpose, item.song_title, item.created_at) == (
            creator.id, "concert", "Song & name", rehearsal.created_at,
        )
    if len(fragments) == 2:
        assert fragments[1].reminded_evening_at is None
        assert fragments[1].reminded_soon_at is None
    assert await bookings.get_band_booked_minutes_in_window(session, band.id, NOW) == 180 - returned
    assert await bookings.get_band_booked_minutes_on_date(session, band.id, NOW.date()) == 180 - returned
    assert await bookings.count_band_future_bookings(session, band.id, NOW) == bool(remaining)

    events = (await session.scalars(select(ScheduleChange).where(ScheduleChange.reason == body["title"]))).all()
    assert len(events) == 2 + (len(remaining) == 2)
    original = next(event for event in events if event.booking_id == rehearsal.id)
    assert original.before["start"] == "15:00" and original.before["end"] == "18:00"
    assert original.actor_id == admin.id
    audit = await session.scalar(select(AuditLog).where(AuditLog.action == "booking.staff_create"))
    assert audit.actor_id == admin.id
    schedule = (await client.get("/webapp/api/schedule")).json()
    assert next(item for item in schedule["bookings"] if item["id"] == closure_id)["is_closure"]
    assert not any(slot == bounds[0] for slot in schedule["free_slots"][DAY])

    published.clear()
    freeze_now(datetime(2026, 10, 14, 18, 45))
    retry = await client.post(CLOSURE, json=commit_body, headers=headers)
    assert retry.json() == result.json()
    mismatched = await client.post(CLOSURE, json={**commit_body, "title": "Different"}, headers=headers)
    assert mismatched.status_code == 409
    assert published == []


async def test_admin_permission_and_stale_preview(client, session, make_user, make_band, freeze_now, published):
    freeze_now(NOW)
    member = await make_user()
    dsvr = await make_user(role="dsvr", group_slug=None)
    admin = await make_user(role="admin")
    band = await make_band(member, "Band")
    body = closure_body()
    headers = tg(admin.telegram_id)
    preview = await client.post(f"{CLOSURE}/preview", json=body, headers=headers)
    assert preview.status_code == 200, preview.text
    assert preview.json()["bookings"] == []
    commit = {**body, "token": preview.json()["token"]}
    for user in (member, dsvr):
        assert (await client.post(f"{CLOSURE}/preview", json=body, headers=tg(user.telegram_id))).status_code == 403
        assert (await client.post(CLOSURE, json=commit, headers=tg(user.telegram_id))).status_code == 403
    assert (await client.post(CLOSURE, json=commit)).status_code == 401
    invalid = await client.post(f"{CLOSURE}/preview", json={**body, "start_time": "16:10"}, headers=headers)
    assert invalid.status_code == 409
    assert (await client.post(f"{CLOSURE}/preview", json={**body, "title": " "}, headers=headers)).status_code == 422

    await bookings.create_booking(session, member.telegram_id, band.id, NOW.date(), time(16), time(17), "self", None)
    published.clear()
    stale = await client.post(CLOSURE, json=commit, headers=headers)
    assert stale.status_code == 409 and stale.json()["code"] == "closure_changed"
    assert await bookings.get_band_booked_minutes_in_window(session, band.id, NOW) == 60
    assert published == []


async def test_closing_middle_of_ongoing_rehearsal_does_not_create_weekly_quota_usage(
    client, session, make_user, make_band, freeze_now,
):
    freeze_now(NOW)
    leader = await make_user(notifications_enabled=False)
    band = await make_band(leader, "Band")
    admin = await make_user(role="admin")
    await bookings.create_booking(session, leader.telegram_id, band.id, NOW.date(), time(15), time(18), "self", None)
    ongoing = datetime(2026, 10, 14, 15, 15)
    freeze_now(ongoing)
    body = closure_body()
    headers = tg(admin.telegram_id)
    preview = await client.post(f"{CLOSURE}/preview", json=body, headers=headers)
    row, = preview.json()["bookings"]
    assert row["returned_minutes"] == 0 and row["notifications"] == []
    closed = await client.post(CLOSURE, json={**body, "token": preview.json()["token"]}, headers=headers)
    assert closed.status_code == 200, closed.text
    assert await bookings.get_band_booked_minutes_in_window(session, band.id, ongoing) == 0
    assert await bookings.get_band_booked_minutes_on_date(session, band.id, NOW.date()) == 120

    freeze_now(datetime(2026, 10, 14, 16, 30))
    schedule = (await client.get("/webapp/api/schedule")).json()
    assert any(row["is_closure"] for row in schedule["bookings"])


async def test_whole_day_closure_notifies_each_enabled_contact_in_their_language(
    client, session, make_user, make_band, freeze_now, published,
):
    from datetime import date, timedelta

    from app.db.models import BandMember, MoveRequest

    freeze_now(NOW)
    leader = await make_user(language="ru")
    creator = await make_user(language="en")
    personal = await make_user(language="kz")
    admin = await make_user(role="admin")
    dsvr = await make_user(role="dsvr")
    band = await make_band(leader, "Band")
    session.add(BandMember(band_id=band.id, user_id=creator.id))
    await session.commit()
    day = date(2026, 10, 15)
    rehearsal = await bookings.create_booking(session, creator.telegram_id, band.id, day, time(16), time(17), "self", None)
    session.add(Booking(created_by_id=personal.id, booking_date=day, start_time=time(17), end_time=time(18), purpose="personal"))
    request = MoveRequest(
        booking_id=rehearsal.id, requester_id=personal.id, proposed_date=day, proposed_start=time(18),
        proposed_end=time(19), expires_at=NOW + timedelta(hours=24),
    )
    session.add(request)
    await session.commit()

    headers = tg(admin.telegram_id)
    body = {**closure_body("08:00", "21:00"), "booking_date": day.isoformat()}
    first_preview = (await client.post(f"{CLOSURE}/preview", json=body, headers=headers)).json()
    assert len(first_preview["bookings"]) == 2
    notices = [n for row in first_preview["bookings"] for n in row["notifications"]]
    assert {n["telegram_id"]: n["text"].split(":")[0] for n in notices} == {
        creator.telegram_id: "Room unavailable", leader.telegram_id: "Зал занят", personal.telegram_id: "Зал бос емес",
    }
    leader.notifications_enabled = False
    await session.commit()
    published.clear()
    stale = await client.post(CLOSURE, json={**body, "token": first_preview["token"]}, headers=headers)
    assert stale.status_code == 409 and published == []
    preview = (await client.post(f"{CLOSURE}/preview", json=body, headers=headers)).json()
    closed = await client.post(CLOSURE, json={**body, "token": preview["token"]}, headers=headers)
    assert closed.status_code == 200, closed.text
    assert {event["telegram_id"]: event["text"] for event in published if event["type"] == "notify"} == {
        n["telegram_id"]: n["text"] for row in preview["bookings"] for n in row["notifications"]
    }
    await session.refresh(request)
    assert request.status == "cancelled" and request.resolved_by_id == admin.id
    takeover = await client.post("/webapp/api/priority", json=body, headers=tg(dsvr.telegram_id))
    assert takeover.status_code == 409 and takeover.json()["code"] == "staff_time"
