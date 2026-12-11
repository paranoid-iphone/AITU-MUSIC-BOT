"""Mini App of the approved club mockup: registration in the app, invites, notices, people's cards, the club's bands,
moving a booking to another owner, limits, reminder moments and what counts as "my" rehearsal."""
from datetime import datetime, time, timedelta

from sqlalchemy import select

from app.db import models
from app.services import bookings, reminders
from app.services import users as user_service
from tests.test_webapp import NOW, client, tg  # noqa: F401  (`client` is a fixture)
from tests.test_webapp_auth import init_data

FORM = {"first_name": "иван", "last_name": "петров", "study_group": " se-2405 "}


def fresh(telegram_id: int, **extra) -> dict[str, str]:
    """The signature of someone who opened the app from Telegram: `extra` goes into the Telegram user."""
    import json

    user = json.dumps({"id": telegram_id, "first_name": "Ваня", **extra})
    return {"X-Telegram-Init-Data": init_data(telegram_id, user=user)}


async def user_by_tid(session, telegram_id):
    session.expire_all()
    return await session.scalar(select(models.User).where(models.User.telegram_id == telegram_id))


async def test_a_newcomer_registers_from_the_app_and_admins_hear_of_it(client, session, published):
    response = await client.post("/webapp/api/register", json={**FORM, "language": "kz"}, headers=fresh(555001, username="vanya"))
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "pending", "joined": None}
    user = await user_by_tid(session, 555001)
    assert (user.first_name, user.last_name, user.study_group) == ("Иван", "Петров", "SE-2405")
    assert (user.status, user.language, user.telegram_username) == ("pending", "kz", "vanya")
    assert user.applied_at is not None and user.group_id is not None
    assert {"type": "registration", "telegram_id": 555001} in published

    me = (await client.get("/webapp/api/me", headers=tg(555001))).json()
    assert me["registered"] is True and me["status"] == "pending" and me["applied_at"]


async def test_registration_with_a_band_code_joins_the_band_once_approved(client, session, make_user, make_band, published):
    leader = await make_user(first_name="Аружан", last_name="Сейтова")
    band = await make_band(leader, "Синий аккорд")
    band_id, leader_tid = band.id, leader.telegram_id
    body = {**FORM, "band_code": band.invite_code.lower(), "instrument_role": "гитара"}
    assert (await client.post("/webapp/api/register", json=body, headers=fresh(555002))).json()["joined"] == "Синий аккорд"
    me = (await client.get("/webapp/api/me", headers=tg(555002))).json()
    assert me["pending_band"] == {"kind": "join", "name": "Синий аккорд"}

    admin = await make_user(role="admin")
    published.clear()
    approved = await client.post("/webapp/api/admin/users/555002/approve", headers=tg(admin.telegram_id))
    assert approved.status_code == 200, approved.text
    newcomer = await user_by_tid(session, 555002)
    member = await session.scalar(select(models.BandMember).where(models.BandMember.user_id == newcomer.id))
    assert (member.band_id, member.instrument_role, member.is_owner) == (band_id, "гитара", False)
    assert newcomer.pending_band_action is None

    told = {event["telegram_id"]: event["text"] for event in published if event["type"] == "notify"}
    assert "Вы в коллективе «Синий аккорд»" in told[555002]
    assert told[leader_tid] == "Новый участник в коллективе «Синий аккорд»: Иван Петров · гитара"
    notices = (await client.get("/webapp/api/notices", headers=tg(leader_tid))).json()["notices"]
    assert [item["text"] for item in notices] == [told[leader_tid]]


async def test_band_news_stay_in_the_app_when_band_notifications_are_off(client, session, make_user, make_band, published):
    leader = await make_user(band_notifications_enabled=False)
    band = await make_band(leader, "Лофт")
    await client.post("/webapp/api/register", json={**FORM, "band_code": band.invite_code}, headers=fresh(555003))
    admin = await make_user(role="admin")
    published.clear()
    await client.post("/webapp/api/admin/users/555003/approve", headers=tg(admin.telegram_id))
    assert leader.telegram_id not in {event["telegram_id"] for event in published if event["type"] == "notify"}
    assert len((await client.get("/webapp/api/notices", headers=tg(leader.telegram_id))).json()["notices"]) == 1


async def test_registration_naming_a_new_band_creates_it_on_approval(client, session, make_user):
    await client.post("/webapp/api/register", json={**FORM, "band_name": " Север "}, headers=fresh(555004))
    admin = await make_user(role="admin")
    await client.post("/webapp/api/admin/users/555004/approve", headers=tg(admin.telegram_id))
    newcomer = await user_by_tid(session, 555004)
    newcomer_id = newcomer.id
    band = await session.scalar(select(models.Band).where(models.Band.name == "Север"))
    assert band is not None and band.creator_id == newcomer_id and band.invite_code
    member = await session.scalar(select(models.BandMember).where(models.BandMember.band_id == band.id))
    assert (member.user_id, member.is_owner) == (newcomer_id, True)


async def test_registration_refuses_members_banned_people_and_unknown_codes(client, make_user):
    member = await make_user()
    already = await client.post("/webapp/api/register", json=FORM, headers=fresh(member.telegram_id))
    assert already.status_code == 409 and already.json()["code"] == "already_registered"
    banned = await make_user(status="banned")
    assert (await client.post("/webapp/api/register", json=FORM, headers=fresh(banned.telegram_id))).status_code == 403
    unknown = await client.post("/webapp/api/register", json={**FORM, "band_code": "NOPE1234"}, headers=fresh(555005))
    assert unknown.status_code == 404 and unknown.json()["code"] == "invite_not_found"
    assert (await client.post("/webapp/api/register", json=FORM)).status_code == 401
    short = await client.post("/webapp/api/register", json={**FORM, "first_name": "И"}, headers=fresh(555006))
    assert short.status_code == 422


async def test_registration_needs_a_fresh_sign_in(client):
    stale = {"X-Telegram-Init-Data": init_data(555007, age=2 * 60 * 60)}
    assert (await client.post("/webapp/api/register", json=FORM, headers=stale)).status_code == 401


async def test_a_pending_newcomer_sees_the_schedule_fixes_the_application_and_picks_a_language(client, session, make_user):
    pending = await make_user(status="pending")
    assert (await client.get("/webapp/api/notices", headers=tg(pending.telegram_id))).json() == {"notices": []}
    assert (await client.get("/webapp/api/concerts/today-dress", headers=tg(pending.telegram_id))).json() == {"items": []}
    assert (await client.get("/webapp/api/notices", headers=tg(777999))).json() == {"notices": []}  # no record yet

    fixed = await client.put(
        "/webapp/api/me", json={"first_name": "пётр", "last_name": "сидоров", "study_group": "it-2401"}, headers=tg(pending.telegram_id)
    )
    assert fixed.json() == {"first_name": "Пётр", "last_name": "Сидоров", "study_group": "IT-2401"}
    assert (await client.put("/webapp/api/me/language", json={"language": "en"}, headers=tg(pending.telegram_id))).json() == {"language": "en"}
    assert (await user_by_tid(session, pending.telegram_id)).language == "en"

    banned = await make_user(status="banned")
    body = {"first_name": "Пётр", "last_name": "Сидоров", "study_group": "IT-2401"}
    assert (await client.put("/webapp/api/me", json=body, headers=tg(banned.telegram_id))).status_code == 404


async def test_an_invite_link_shows_the_band_its_leader_and_members(client, session, make_user, make_band):
    from app.services import bands as band_service

    leader = await make_user(first_name="Аружан", last_name="Сейтова")
    band = await make_band(leader, "Синий аккорд")
    for first in ("Тимур", "Алия", "Ерлан", "Мадина"):
        joiner = await make_user(first_name=first)
        await band_service.join_band(session, joiner.telegram_id, band.invite_code, "гитара")
    invite = (await client.get(f"/webapp/api/invites/{band.invite_code.lower()}", headers=tg(555010))).json()
    assert invite == {
        "code": band.invite_code,
        "band": "Синий аккорд",
        "from": "Аружан Сейтова",
        "member_count": 5,
        "member_names": ["Аружан", "Тимур", "Алия"],
    }
    missing = await client.get("/webapp/api/invites/NOPE1234", headers=tg(555010))
    assert missing.status_code == 404 and missing.json()["code"] == "invite_not_found"


async def test_notices_are_the_viewers_own_and_go_away_when_dismissed(client, session, make_user):
    from app.services import notices as notice_service

    owner, other = await make_user(), await make_user()
    notice_service.tell(session, owner, "Бронь перенесли")
    await session.commit()
    [notice] = (await client.get("/webapp/api/notices", headers=tg(owner.telegram_id))).json()["notices"]
    assert (await client.delete(f"/webapp/api/notices/{notice['id']}", headers=tg(other.telegram_id))).status_code == 404
    assert (await client.delete(f"/webapp/api/notices/{notice['id']}", headers=tg(owner.telegram_id))).json() == {"ok": True}
    assert (await client.get("/webapp/api/notices", headers=tg(owner.telegram_id))).json() == {"notices": []}


async def test_a_persons_card_is_public_for_members_and_full_for_moderators(client, session, make_user, make_band):
    person = await make_user(first_name="Тимур", last_name="Ахметов", telegram_username="timur")
    await make_band(person, "Лофт")
    viewer = await make_user()
    card = (await client.get(f"/webapp/api/people/{person.telegram_id}", headers=tg(viewer.telegram_id))).json()
    assert card == {
        "telegram_id": person.telegram_id,
        "first_name": "Тимур",
        "last_name": "Ахметов",
        "telegram_username": "timur",
        "study_group": "SE-2401",
        "bands": [{"name": "Лофт", "role": "owner", "lead": True}],
    }
    admin = await make_user(role="admin")
    full = (await client.get(f"/webapp/api/people/{person.telegram_id}", headers=tg(admin.telegram_id))).json()
    assert full["status"] == "approved" and full["bands"] == card["bands"] and "roles" in full

    pending = await make_user(status="pending")
    assert (await client.get(f"/webapp/api/people/{pending.telegram_id}", headers=tg(viewer.telegram_id))).status_code == 404


async def test_admin_user_list_puts_applications_first_oldest_first(client, session, make_user):
    admin = await make_user(role="admin")
    late = await make_user(status="pending", applied_at=datetime(2026, 12, 8, 8, 5))
    early = await make_user(status="pending", applied_at=datetime(2026, 12, 7, 19, 20))
    users = (await client.get("/webapp/api/admin/users", headers=tg(admin.telegram_id))).json()["users"]
    assert [item["telegram_id"] for item in users[:2]] == [early.telegram_id, late.telegram_id]
    assert users[0]["created_at"] == "2026-12-07T19:20:00"  # «Заявка от»: when the application was sent
    assert all(item["status"] != "pending" for item in users[2:])


async def test_club_bands_are_for_staff_who_do_not_play_in_them(client, session, make_user, make_band):
    leader = await make_user()
    await make_band(leader, "Север")
    admin = await make_user(role="admin")
    assert [b["name"] for b in (await client.get("/webapp/api/bands/club", headers=tg(admin.telegram_id))).json()["bands"]] == ["Север"]
    assert (await client.get("/webapp/api/bands/club", headers=tg(leader.telegram_id))).json() == {"bands": []}


async def booked(session, make_user, make_band, freeze_now, hours=2, purpose="self"):
    freeze_now(NOW)
    leader = await make_user(first_name="Иван", last_name="Петров")
    band = await make_band(leader, "Rockers")
    other = await make_band(leader, "Echo")
    booking = await bookings.create_booking(
        session, leader.telegram_id, band.id, NOW.date() + timedelta(days=1), time(15), time(15 + hours), purpose, "Song"
    )
    return leader, band, other, booking


async def test_a_booking_moves_to_another_band_of_the_editor_and_keeps_its_purpose(client, session, make_user, make_band, freeze_now):
    leader, band, other, booking = await booked(session, make_user, make_band, freeze_now, purpose="concert")
    other_id, booking_id = other.id, booking.id
    options = (await client.get(f"/webapp/api/bookings/{booking.id}/owner-options", headers=tg(leader.telegram_id))).json()["options"]
    assert [(item["kind"], item["label"]) for item in options][:2] == [("band", "Rockers"), ("band", "Echo")]
    assert options[0]["used_minutes"] == 0  # without the booking being edited

    moved = await client.patch(f"/webapp/api/bookings/{booking.id}", json={"band_id": other_id}, headers=tg(leader.telegram_id))
    assert moved.status_code == 200, moved.text
    session.expire_all()
    row = await session.get(models.Booking, booking_id)
    assert (row.band_id, row.purpose) == (other_id, "concert")
    leader_tid = (await session.get(models.User, row.created_by_id)).telegram_id

    unchanged = await client.patch(f"/webapp/api/bookings/{booking_id}", json={"song_title": "New"}, headers=tg(leader_tid))
    assert unchanged.status_code == 200
    session.expire_all()
    assert (await session.get(models.Booking, booking_id)).band_id == other_id


async def test_a_booking_cannot_move_to_someone_elses_band(client, session, make_user, make_band, freeze_now):
    leader, band, other, booking = await booked(session, make_user, make_band, freeze_now)
    stranger_band = await make_band(await make_user(), "Чужие")
    response = await client.patch(f"/webapp/api/bookings/{booking.id}", json={"band_id": stranger_band.id}, headers=tg(leader.telegram_id))
    assert response.status_code == 403


async def test_limits_say_whether_the_viewer_may_book_past_them(client, session, make_user, make_band, freeze_now):
    leader, band, other, booking = await booked(session, make_user, make_band, freeze_now)
    plain = (await client.get(f"/webapp/api/limits?band_id={band.id}", headers=tg(leader.telegram_id))).json()
    assert plain["can_exceed"] is False and plain["limit_minutes"] == plain["weekly_limit_minutes"]
    assert plain["used_minutes"] == 120

    admin = await make_user(role="admin")
    from app.services import bands as band_service

    await band_service.join_band(session, admin.telegram_id, band.invite_code, "гитара")
    assert (await client.get(f"/webapp/api/limits?band_id={band.id}", headers=tg(admin.telegram_id))).json()["can_exceed"] is True


async def test_staff_time_and_strangers_band_bookings_are_not_my_rehearsals(client, session, make_user, make_band, freeze_now):
    admin = await make_user(role="admin")
    freeze_now(NOW)
    day = NOW.date() + timedelta(days=1)
    session.add(models.Booking(band_id=None, created_by_id=admin.id, booking_date=day, start_time=time(10), end_time=time(11),
                               purpose="staff", status="confirmed", song_title="Уборка"))  # the admin's club work, not a rehearsal
    await session.commit()
    stranger_band = await make_band(await make_user(), "Север")
    session.add(models.Booking(band_id=stranger_band.id, created_by_id=admin.id, booking_date=day, start_time=time(12), end_time=time(13),
                               purpose="self", status="confirmed", song_title="Чужая"))  # booked by staff for a band they do not play in
    await session.commit()
    own_band = await make_band(admin, "Свои")
    own = await bookings.create_booking(session, admin.telegram_id, own_band.id, day, time(14), time(15), "self", "Своя")

    mine = (await client.get("/webapp/api/my-bookings", headers=tg(admin.telegram_id))).json()["bookings"]
    assert [item["id"] for item in mine] == [own.id]
    grid = (await client.get("/webapp/api/schedule", headers=tg(admin.telegram_id))).json()["bookings"]
    assert {item["song_title"]: item["is_mine"] for item in grid} == {"Уборка": False, "Чужая": False, "Своя": True}


async def test_reminders_come_at_the_moments_each_person_chose(session, make_user, make_band, published, freeze_now):
    early = await make_user(reminder_offsets="180,30")
    band = await make_band(early, "Echo")
    usual = await make_user()  # the default: the evening before and 2 h ahead
    from app.services import bands as band_service

    await band_service.join_band(session, usual.telegram_id, band.invite_code, "bass")
    day = datetime(2026, 10, 15)
    session.add(models.Booking(band_id=band.id, created_by_id=early.id, booking_date=day.date(), start_time=time(18), end_time=time(20),
                               purpose="self", status="confirmed", created_at=datetime(2026, 10, 1)))
    await session.commit()

    def sent_at(hour, minute=0, on=day):
        freeze_now(on.replace(hour=hour, minute=minute))
        published.clear()
        return reminders.send_reminders(session)

    await sent_at(20, 5, day - timedelta(days=1))
    assert {e["telegram_id"] for e in published if e["type"] == "rehearsal_reminder"} == {usual.telegram_id}
    await sent_at(15, 0)
    [event] = [e for e in published if e["type"] == "rehearsal_reminder"]
    assert event["telegram_id"] == early.telegram_id and event["text"].startswith("🔔 Сегодня в 18:00")
    await sent_at(16, 0)
    assert {e["telegram_id"] for e in published if e["type"] == "rehearsal_reminder"} == {usual.telegram_id}
    await sent_at(16, 1)
    assert [e for e in published if e["type"] == "rehearsal_reminder"] == []  # each moment once
    await sent_at(17, 30)
    assert {e["telegram_id"] for e in published if e["type"] == "rehearsal_reminder"} == {early.telegram_id}


async def test_reminder_choices_are_saved_from_the_profile(client, session, make_user):
    user = await make_user()
    body = {"notifications_enabled": True, "rehearsal_reminders_enabled": True, "band_notifications_enabled": False,
            "reminder_offsets": ["60", "evening"]}
    saved = (await client.put("/webapp/api/me/notifications", json=body, headers=tg(user.telegram_id))).json()
    assert saved["band_notifications_enabled"] is False and saved["reminder_offsets"] == ["evening", "60"]
    assert user_service.reminder_offsets(await user_by_tid(session, user.telegram_id)) == ["evening", "60"]
    bad = await client.put("/webapp/api/me/notifications", json={**body, "reminder_offsets": ["5"]}, headers=tg(user.telegram_id))
    assert bad.status_code == 422


async def test_an_approved_account_without_a_profile_fills_it_in_instead_of_looping(client, session, make_user, make_band, published):
    """/me sent them to the registration form while /register answered "already registered" (an initial admin who only
    pressed /start, or an account from before the app asked for the study group)."""
    leader = await make_user(first_name="Аружан")
    band = await make_band(leader, "Синий аккорд")
    old = await make_user(first_name=None, last_name=None)
    old.study_group = None
    await session.commit()
    tid, band_id = old.telegram_id, band.id
    assert (await client.get("/webapp/api/me", headers=tg(tid))).json()["registered"] is False

    published.clear()
    body = {**FORM, "band_code": band.invite_code, "instrument_role": "бас"}
    response = await client.post("/webapp/api/register", json=body, headers=fresh(tid))
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "approved", "joined": "Синий аккорд"}
    user = await user_by_tid(session, tid)
    assert (user.first_name, user.last_name, user.study_group, user.status) == ("Иван", "Петров", "SE-2405", "approved")
    member = await session.scalar(select(models.BandMember).where(models.BandMember.user_id == user.id))
    assert (member.band_id, member.instrument_role) == (band_id, "бас")
    assert not any(event["type"] == "registration" for event in published)  # nothing for the moderators
    me = (await client.get("/webapp/api/me", headers=tg(tid))).json()
    assert me["registered"] is True and me["status"] == "approved"

    again = await client.post("/webapp/api/register", json=FORM, headers=fresh(tid))
    assert again.status_code == 409 and again.json()["code"] == "already_registered"


async def test_an_initial_admin_who_only_pressed_start_registers_in_the_app(client, session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "initial_admin_ids", property(lambda self: {555090}))
    await user_service.upsert_telegram_user(session, 555090, "boss", "Boss")  # the bot's /start
    await session.commit()
    assert (await client.get("/webapp/api/me", headers=tg(555090))).json()["registered"] is False
    response = await client.post("/webapp/api/register", json=FORM, headers=fresh(555090))
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "approved", "joined": None}
    me = (await client.get("/webapp/api/me", headers=tg(555090))).json()
    assert (me["registered"], me["first_name"], me["is_admin"]) == (True, "Иван", True)
