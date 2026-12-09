"""The admin journal (one feed of bookings and actions) and the hours-per-person report of the Mini App."""
from datetime import datetime, time

from app.services import bands, bookings, roles, users
from tests.test_webapp import client, tg  # noqa: F401  (`client` is a fixture)

API = "/webapp/api/admin"
NOW = datetime(2026, 12, 9, 12, 0)  # a Wednesday


def text(item) -> str:
    return "".join(part if isinstance(part, str) else part.get("band") or part["person"]["name"] for part in item["parts"])


async def test_journal_merges_bookings_and_actions_and_links_people(client, session, make_user, make_band, freeze_now):
    freeze_now(NOW)
    admin = await make_user(role="admin", first_name="Данияр", last_name="Омаров")
    leader = await make_user(first_name="Аружан", last_name="Сейтова")
    newbie = await make_user(first_name="Тимур", last_name="Ахметов")
    band = await make_band(leader, "Синий аккорд")
    await bands.join_band(session, newbie.telegram_id, band.invite_code, "гитара")
    await bookings.create_booking(session, leader.telegram_id, band.id, NOW.date(), time(15), time(16), "self", "Первый аккорд")
    await roles.assign_role(session, admin.telegram_id, str(newbie.telegram_id), [r for r in await roles.list_roles(session, admin.telegram_id) if r["name"] == "ДСВР"][0]["id"], None)

    data = (await client.get(f"{API}/journal", headers=tg(admin.telegram_id))).json()
    assert data["today"] == "2026-12-09"
    kinds = [item["type"] for item in data["items"]]
    assert {"booking", "member", "band", "role"} <= set(kinds)
    booking = next(item for item in data["items"] if item["type"] == "booking")
    assert booking["actor"]["name"] == "Аружан Сейтова"
    assert {"band": "Синий аккорд"} in booking["parts"] and "09.12 15:00–16:00" in text(booking)
    joined = next(item for item in data["items"] if item["type"] == "member")
    assert {"person": {"telegram_id": newbie.telegram_id, "name": "Тимур Ахметов", "telegram_username": newbie.telegram_username}} in joined["parts"]

    only_roles = (await client.get(f"{API}/journal", params={"type": "role"}, headers=tg(admin.telegram_id))).json()["items"]
    assert only_roles and all(item["type"] == "role" for item in only_roles)
    about = (await client.get(f"{API}/journal", params={"person": newbie.telegram_id}, headers=tg(admin.telegram_id))).json()["items"]
    assert {item["type"] for item in about} == {"member", "role"}  # he joined and was given a role; the booking is not his
    found = (await client.get(f"{API}/journal", params={"q": "Первый"}, headers=tg(admin.telegram_id))).json()["items"]
    assert [item["type"] for item in found] == ["booking"]


async def test_journal_without_audit_view_shows_only_bookings(client, session, make_user, make_band, make_group_admin, freeze_now):
    freeze_now(NOW)
    leader = await make_user()
    band = await make_band(leader, "Rockers")
    await bookings.create_booking(session, leader.telegram_id, band.id, NOW.date(), time(15), time(16), "self", "Song")
    group_admin = await make_user()
    await make_group_admin(group_admin, "music")

    items = (await client.get(f"{API}/journal", headers=tg(group_admin.telegram_id))).json()["items"]
    assert items and {item["type"] for item in items} == {"booking"}
    assert (await client.get(f"{API}/journal", headers=tg(leader.telegram_id))).status_code == 403


async def test_registration_from_the_app_is_in_the_journal(client, session, make_user, freeze_now):
    freeze_now(NOW)
    admin = await make_user(role="admin")
    await users.register_from_app(session, {"id": 777001, "username": "alikhan"}, "Алихан", "Касым", "SE-2405", None, None, None, "ru")
    items = (await client.get(f"{API}/journal", params={"type": "user"}, headers=tg(admin.telegram_id))).json()["items"]
    assert text(items[0]) == "подал(а) заявку: Алихан Касым, SE-2405"
    assert items[0]["parts"][1]["person"]["telegram_id"] == 777001


async def test_hours_count_to_whoever_booked_by_calendar_week(client, session, make_user, make_band, freeze_now):
    admin = await make_user(role="admin")
    leader = await make_user(first_name="Аружан", last_name="Сейтова")
    other = await make_user(first_name="Тимур", last_name="Ахметов")
    band = await make_band(leader, "Rockers")
    await bands.join_band(session, other.telegram_id, band.invite_code, "гитара")
    freeze_now(datetime(2026, 12, 1, 9, 0))  # last week's Tuesday: book then
    await bookings.create_booking(session, leader.telegram_id, band.id, datetime(2026, 12, 2).date(), time(12), time(14), "self", "Old")
    freeze_now(NOW)
    await bookings.create_booking(session, leader.telegram_id, band.id, NOW.date(), time(15), time(16), "self", "Song")
    await bookings.create_booking(session, other.telegram_id, band.id, datetime(2026, 12, 11).date(), time(10), time(11, 30), "self", None)
    await bookings.create_booking(session, other.telegram_id, None, datetime(2026, 12, 12).date(), time(12), time(13), "personal", None)
    await bookings.create_priority_booking(session, admin.telegram_id, datetime(2026, 12, 13).date(), time(12), time(18), "Уборка")

    week = (await client.get(f"{API}/hours", headers=tg(admin.telegram_id))).json()
    assert (week["from"], week["to"], week["total_minutes"]) == ("07.12", "13.12", 60 + 90 + 60)  # the room's own time is left out
    first, second = week["rows"]
    assert (first["name"], first["minutes"], first["personal_minutes"]) == ("Тимур Ахметов", 150, 60)
    assert first["bands"] == [{"name": "Rockers", "minutes": 90}] and len(first["bookings"]) == 2
    assert (second["name"], second["minutes"], second["weeks"]) == ("Аружан Сейтова", 60, [60, 120, 0, 0])
    last = (await client.get(f"{API}/hours", params={"week": -1}, headers=tg(admin.telegram_id))).json()
    assert [(row["name"], row["minutes"]) for row in last["rows"]] == [("Аружан Сейтова", 120)]
    assert (await client.get(f"{API}/hours", params={"week": -4}, headers=tg(admin.telegram_id))).status_code == 422
