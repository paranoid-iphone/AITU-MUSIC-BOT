from datetime import datetime, time, timedelta
from io import BytesIO

from openpyxl import load_workbook
from PIL import Image
from sqlalchemy import select

from app.api.routes import webapp_concerts
from app.core.timezone import now_local
from app.db.models import BandMember
from app.services import bookings, concerts, reminders
from tests.test_webapp import client, tg  # noqa: F401

API = "/webapp/api"


async def test_registration_waits_for_moderation_and_applies_invitation(client, session, make_user, make_band):
    leader = await make_user()
    band = await make_band(leader)
    admin = await make_user(role="admin")
    newcomer = 999101
    headers = tg(newcomer, user=f'{{"id":{newcomer},"language_code":"tr"}}')
    assert (await client.get(f"{API}/me", headers=headers)).json()["language"] == "en"
    assert (await client.get(f"{API}/register/invite?code={band.invite_code}", headers=headers)).json()["name"] == band.name
    profile = {"first_name": "Айгерім", "last_name": "Ахметова", "study_group": "SE-2203",
               "band_choice": "join", "invite_code": band.invite_code, "instrument_role": "vocals", "language": "kz"}
    invalid = await client.post(f"{API}/register", json={**profile, "first_name": "SE-2203"}, headers=headers)
    assert invalid.status_code == 422
    response = await client.post(f"{API}/register", json=profile, headers=headers)
    assert response.status_code == 200, response.text
    assert (await client.get(f"{API}/me", headers=headers)).json()["registration_band"] == band.name
    assert (await client.get(f"{API}/bands", headers=headers)).status_code == 403
    assert len((await session.scalars(select(BandMember.id).where(BandMember.band_id == band.id))).all()) == 1

    response = await client.post(f"{API}/admin/users/{newcomer}/approve", headers=tg(admin.telegram_id))
    assert response.status_code == 200, response.text
    assert (await client.get(f"{API}/bands", headers=headers)).json()["bands"][0]["id"] == band.id
    me = (await client.get(f"{API}/me", headers=headers)).json()
    assert me["tour_pending"] and me["language"] == "kz"
    assert (await client.post(f"{API}/me/tour", headers=headers)).status_code == 200
    assert not (await client.get(f"{API}/me", headers=headers)).json()["tour_pending"]


async def test_concert_limits_selection_order_dress_and_export(client, session, make_user, make_band, monkeypatch):
    now = datetime(2026, 12, 8, 10)
    for module in (webapp_concerts, concerts):
        monkeypatch.setattr(module, "now_local", lambda: now)
    leader = await make_user()
    admin = await make_user(role="admin")
    band = await make_band(leader)
    member = await session.scalar(select(BandMember).where(BandMember.band_id == band.id))
    user_headers, admin_headers = tg(leader.telegram_id), tg(admin.telegram_id)
    payload = {"title": "Winter", "event_date": "2026-12-08", "start_time": "20:00", "limits": {"vocals": 1}}
    assert (await client.post(f"{API}/concerts", json=payload, headers=user_headers)).status_code == 403
    created = await client.post(f"{API}/concerts", json=payload, headers=admin_headers)
    assert created.status_code == 200, created.text
    path = f"{API}/concerts/{created.json()['id']}"
    entry = {"band_id": band.id, "song_title": "Song", "video_url": "https://example.test/a", "members": {str(member.id): "vocals"}}
    first = await client.post(f"{path}/applications", json=entry, headers=user_headers)
    assert first.status_code == 200, first.text
    first_id = first.json()["id"]
    assert (await client.post(f"{path}/applications", json=entry, headers=user_headers)).status_code == 409
    second = await client.post(f"{path}/applications", json={**entry, "song_title": "Second", "members": {str(member.id): "guitar"}}, headers=user_headers)
    assert second.status_code == 200, second.text
    second_id = second.json()["id"]
    assert (await client.post(f"{path}/stage", headers=admin_headers)).status_code == 200
    assert (await client.post(f"{path}/publish", headers=admin_headers)).status_code == 409

    async def decide(application_id, status):
        return await client.post(f"{path}/decision", json={"application_id": application_id, "status": status, "comment": "Review"}, headers=admin_headers)

    assert (await decide(first_id, "revise")).status_code == 200
    revised = await client.post(f"{path}/applications/{first_id}/resubmit", json={"video_url": "https://example.test/b"}, headers=user_headers)
    assert revised.status_code == 200, revised.text
    for number in (first_id, second_id):
        assert (await decide(number, "accepted")).status_code == 200
    assert (await client.post(f"{path}/publish", headers=admin_headers)).status_code == 200
    assert (await client.put(f"{path}/order", json={"application_ids": [second_id, first_id]}, headers=admin_headers)).status_code == 200
    assert (await client.get(path, headers=user_headers)).json()["order"] == []
    order = await client.post(f"{path}/order-publish", headers=admin_headers)
    assert [item["id"] for item in order.json()["order"]] == [second_id, first_id]
    dress = await client.put(f"{path}/dress", json={"start": "2026-12-08T17:00", "end": "2026-12-08T19:00"}, headers=admin_headers)
    assert dress.status_code == 200, dress.text
    assert (await client.get(f"{API}/design/today-dress", headers=user_headers)).json()["concerts"][0]["order"] == order.json()["order"]
    export = await client.get(f"{path}/dsvr.xlsx", headers=admin_headers)
    assert export.status_code == 200
    sheet = load_workbook(BytesIO(export.content)).active
    assert (sheet.max_row, sheet.max_column) == (2, 3)


async def test_history_photo_is_private_and_deletable(client, make_user):
    owner, stranger = await make_user(), await make_user()
    headers = tg(owner.telegram_id)
    item = await client.post(f"{API}/history", headers=headers, json={
        "title": "Festival", "event_date": "2026-10-08", "role_at_event": "Guitar",
    })
    assert item.status_code == 200, item.text
    item_id = item.json()["id"]
    data = BytesIO()
    Image.new("RGB", (15, 15)).save(data, format="PNG")
    upload = await client.post(f"{API}/history/photos/{item_id}", headers=headers, files={"file": ("proof.png", data.getvalue(), "image/png")})
    assert upload.status_code == 200, upload.text
    path = f"{API}/history/photos/{upload.json()['id']}"
    assert (await client.get(path, headers=headers)).headers["content-type"] == "image/jpeg"
    assert (await client.get(path, headers=tg(stranger.telegram_id))).status_code == 404
    assert (await client.delete(path, headers=tg(stranger.telegram_id))).status_code == 404
    assert (await client.delete(f"{API}/history/{item_id}", headers=headers)).status_code == 200
    assert (await client.get(path, headers=headers)).status_code == 404


async def test_booking_owner_change_and_override_require_rights(client, session, make_user, make_band, freeze_now):
    now = datetime(2026, 10, 14, 12)
    freeze_now(now)
    owner = await make_user()
    first = await make_band(owner, "First")
    second = await make_band(owner, "Second")
    other = await make_band(await make_user(), "Other")
    booking = await bookings.create_booking(session, owner.telegram_id, first.id, now.date(), time(16), time(17), "self", None)
    headers = tg(owner.telegram_id)
    path = f"{API}/bookings/{booking.id}"
    changed = await client.patch(path, json={"band_id": second.id}, headers=headers)
    assert changed.status_code == 200 and changed.json()["band_id"] == second.id, changed.text
    assert (await client.patch(path, json={"band_id": other.id}, headers=headers)).status_code == 403
    assert (await client.post(f"{API}/bookings", headers=headers, json={
        "band_id": second.id, "booking_date": now.date().isoformat(), "start_time": "17:00", "end_time": "18:00",
        "override_limits": True,
    })).status_code == 403


async def test_custom_reminders_route_delivers_each_selected_time_once(client, session, make_user, freeze_now, published):
    booking_at = now_local().replace(hour=20, minute=0, second=0, microsecond=0) + timedelta(days=1)
    if booking_at.weekday() == 6:
        booking_at += timedelta(days=1)
    freeze_now(booking_at - timedelta(hours=5))
    owner = await make_user(language="en")
    headers = tg(owner.telegram_id)
    prefs = {"enabled": True, "bands": True, "reminders": True, "reminder_minutes": [30, 60, 60]}
    assert (await client.put(f"{API}/me/notifications", json=prefs, headers=headers)).status_code == 200
    from app.db.models import Booking
    item = Booking(booking_date=booking_at.date(), start_time=time(20), end_time=time(21), created_by_id=owner.id,
                   purpose="personal", created_at=booking_at - timedelta(days=1))
    session.add(item)
    await session.commit()
    for minutes in (60, 30):
        freeze_now(booking_at - timedelta(minutes=minutes))
        await reminders.send_reminders(session)
        await reminders.send_reminders(session)
    assert len([event for event in published if event["type"] == "rehearsal_reminder"]) == 2
