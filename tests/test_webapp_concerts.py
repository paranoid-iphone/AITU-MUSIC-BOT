"""Concerts in the Mini App: numbers with a video, selection, the list of who passed, the running order, the dress
rehearsal, the band card, and the performance history with photos."""
import base64
from datetime import date, datetime, time, timedelta

from sqlalchemy import select

from app.db import models
from tests.test_webapp import client, tg  # noqa: F401

TODAY = date(2026, 12, 8)
NOW = datetime.combine(TODAY, time(12))
API = "/webapp/api"
JPEG = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 64).decode()


async def _notices(session, user) -> list[str]:
    rows = await session.scalars(select(models.AppNotice.text).where(models.AppNotice.user_id == user.id).order_by(models.AppNotice.id))
    return list(rows)


async def _club(session, make_user, make_band):
    admin = await make_user(role="admin", first_name="Данияр", last_name="Омаров")
    leader = await make_user(first_name="Аружан", last_name="Сейтова")
    drummer = await make_user(first_name="Тимур", last_name="Ахметов")
    nameless = await make_user(first_name="SE-2401", last_name="")
    band = await make_band(leader, "Синий аккорд")
    leader_seat = (await session.scalars(select(models.BandMember).where(models.BandMember.band_id == band.id))).one()
    leader_seat.instrument_role = "вокал"
    session.add_all([
        models.BandMember(band_id=band.id, user_id=drummer.id, instrument_role="барабаны"),
        models.BandMember(band_id=band.id, user_id=nameless.id, instrument_role="бас-гитара"),
    ])
    await session.commit()
    return admin, leader, drummer, nameless, band


async def _create(client, admin, **extra) -> int:
    body = {"title": "Зимний концерт", "date": "2026-12-21", "time": "18:00", "location": "Актовый зал", "deadline": "2026-12-15",
            "limits": {"вокал": 1, "гитара": 2, "бас": 2, "барабаны": 0, "клавишные": 0}, **extra}
    response = await client.post(f"{API}/concerts", json=body, headers=tg(admin.telegram_id))
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def test_a_concert_goes_from_numbers_to_the_running_order(client, session, make_user, make_band, freeze_now):
    freeze_now(NOW)
    admin, leader, drummer, nameless, band = await _club(session, make_user, make_band)
    assert (await client.post(f"{API}/concerts", json={"title": "x", "date": "2026-12-21", "time": "18:00", "deadline": "2026-12-15"},
                              headers=tg(leader.telegram_id))).status_code == 403
    bad = await client.post(f"{API}/concerts", json={"title": "x", "date": "2026-12-21", "time": "18:00", "deadline": "2026-12-22"},
                            headers=tg(admin.telegram_id))
    assert bad.json()["code"] == "concert_dates"
    concert_id = await _create(client, admin)

    # the leader submits a band number with two of its three people, then a solo one
    number = {"band_id": band.id, "title": "Первый аккорд", "video": "https://youtu.be/a", "member_ids": [leader.telegram_id, drummer.telegram_id]}
    assert (await client.post(f"{API}/concerts/{concert_id}/applications", json=number, headers=tg(leader.telegram_id))).status_code == 200
    detail = (await client.get(f"{API}/concerts/{concert_id}", headers=tg(leader.telegram_id))).json()
    assert detail["accepts"] is True and detail["stage"] == "applications"
    assert detail["loads"] == {f"{leader.telegram_id}|вокал": 1, f"{drummer.telegram_id}|барабаны": 1}
    assert [m["category"] for m in detail["my_bands"][0]["members"]] == ["вокал", "барабаны", "бас"]
    # one vocal number per person: a solo vocal would be over the limit
    solo = {"band_id": None, "title": "Сольная", "video": "https://youtu.be/b", "member_ids": []}
    over = await client.post(f"{API}/concerts/{concert_id}/applications", json=solo, headers=tg(leader.telegram_id))
    assert over.status_code == 409 and over.json()["code"] == "number_limit"
    assert over.json()["params"] == {"n": "Аружан Сейтова"}
    assert (await client.post(f"{API}/concerts/{concert_id}/applications", json={**solo, "role": "гитара"},
                              headers=tg(leader.telegram_id))).status_code == 200
    second = {"band_id": band.id, "title": "Огни", "video": "https://youtu.be/c", "member_ids": [drummer.telegram_id, nameless.telegram_id]}
    assert (await client.post(f"{API}/concerts/{concert_id}/applications", json=second, headers=tg(drummer.telegram_id))).status_code == 200

    # a member sees only their numbers, the admin sees all of them
    mine = (await client.get(f"{API}/concerts/{concert_id}", headers=tg(drummer.telegram_id))).json()
    assert [a["title"] for a in mine["applications"]] == ["Первый аккорд", "Огни"]
    full = (await client.get(f"{API}/concerts/{concert_id}", headers=tg(admin.telegram_id))).json()
    assert [(a["title"], a["band_name"], a["status"]) for a in full["applications"]] == [
        ("Первый аккорд", "Синий аккорд", "submitted"), ("Сольная", "Сольно", "submitted"), ("Огни", "Синий аккорд", "submitted"),
    ]
    assert [p["full_name"] for p in full["applications"][2]["people"]] == [True, False]
    ids = [a["id"] for a in full["applications"]]

    step = lambda name, body=None: client.post(f"{API}/concerts/{concert_id}/{name}", json=body or {}, headers=tg(admin.telegram_id))  # noqa: E731
    assert (await step("stage", {"stage": "review"})).status_code == 200
    late = await client.post(f"{API}/concerts/{concert_id}/applications", json={**number, "title": "Поздний"}, headers=tg(leader.telegram_id))
    assert late.json()["code"] == "applications_closed"
    assert (await step("decision", {"id": ids[0], "status": "passed"})).status_code == 200
    assert (await step("decision", {"id": ids[1], "status": "rework", "comment": "Сократите до 4 минут"})).status_code == 200
    assert (await step("publish")).json()["code"] == "decide_all"
    assert (await step("decision", {"id": ids[2], "status": "passed"})).status_code == 200

    # rework: a new video sends the number back to the selection
    again = await client.post(f"{API}/concerts/{concert_id}/resubmit", json={"id": ids[1], "video": "https://youtu.be/b2"}, headers=tg(leader.telegram_id))
    assert again.status_code == 200
    assert (await step("publish")).json()["code"] == "decide_all"
    assert (await step("decision", {"id": ids[1], "status": "rejected", "comment": "Не в этот раз"})).status_code == 200
    assert (await step("publish")).json() == {"told": 5}
    assert await _notices(session, leader) == [
        "«Первый аккорд» прошёл отбор на «Зимний концерт». Время генеральной пришлём отдельно.",
        "«Сольная» не прошёл отбор на «Зимний концерт». Комментарий: Не в этот раз",
    ]

    member_view = (await client.get(f"{API}/concerts/{concert_id}", headers=tg(nameless.telegram_id))).json()
    assert member_view["stage"] == "published" and [a["title"] for a in member_view["program"]] == ["Первый аккорд", "Огни"]
    assert [a["mine"] for a in member_view["program"]] == [False, True]

    assert (await step("order", {"ids": [ids[0]]})).json()["code"] == "order_mismatch"
    assert (await step("order", {"ids": [ids[2], ids[0]]})).status_code == 200
    assert (await step("order-publish")).json() == {"told": 4}
    assert (await _notices(session, nameless))[-1] == "Порядок на генеральной «Зимний концерт»: «Огни» — 1-й номер, открываете концерт."
    assert (await _notices(session, leader))[-1] == "Порядок на генеральной «Зимний концерт»: «Первый аккорд» — 2-й номер, после «Огни»."

    # the dress rehearsal: everyone of the numbers that passed hears once
    bad_dress = await step("dress", {"dress": "2026-12-21", "from": "16:00", "to": "19:00"})
    assert bad_dress.json()["code"] == "dress_before_concert"
    assert (await step("dress", {"dress": "2026-12-20", "from": "16:00", "to": "18:00"})).json() == {"told": 3}
    assert (await _notices(session, drummer))[-1] == "Генеральная «Зимний концерт» — 20.12, 16:00–18:00."

    # swapping the two numbers moves both of them; the next publish tells them again
    assert (await step("order", {"ids": [ids[0], ids[2]]})).status_code == 200
    assert (await step("order-publish")).json() == {"told": 4}
    assert (await step("order-publish")).json() == {"told": 0}

    # the band card lists its numbers; the overview lists the viewer's
    band_card = (await client.get(f"{API}/bands", headers=tg(leader.telegram_id))).json()["bands"][0]
    assert [(c["number"], c["people"]) for c in band_card["concerts"]] == [("Первый аккорд", 2), ("Огни", 2)]
    songs = (await client.get(f"{API}/recent-songs", params={"band_id": band.id}, headers=tg(leader.telegram_id))).json()["songs"]
    assert songs == [{"title": "Первый аккорд", "concert": True}, {"title": "Огни", "concert": True}]
    overview = (await client.get(f"{API}/concerts", headers=tg(leader.telegram_id))).json()
    assert overview["upcoming"][0]["my_numbers"] == [{"title": "Первый аккорд", "status": "passed"}, {"title": "Сольная", "status": "rejected"}]
    assert [a["concert_title"] for a in overview["applications"]] == ["Зимний концерт", "Зимний концерт"]

    # the dress day: the banner over the schedule shows the order
    freeze_now(datetime(2026, 12, 20, 9))
    banner = (await client.get(f"{API}/concerts/today-dress", headers=tg(drummer.telegram_id))).json()
    assert [(item["time"], [a["title"] for a in item["program"]]) for item in banner["items"]] == [("16:00–18:00", ["Первый аккорд", "Огни"])]
    assert (await client.get(f"{API}/concerts/today-dress")).json() == {"items": []}

    # after the concert it is in the history of everyone who played
    freeze_now(datetime(2026, 12, 22, 9))
    history = (await client.get(f"{API}/concerts", headers=tg(drummer.telegram_id))).json()["history"]
    assert [(h["song_title"], h["instrument_role"], h["source"]) for h in history] == [("Первый аккорд", "барабаны", "club"), ("Огни", "барабаны", "club")]
    journal = (await client.get(f"{API}/admin/journal", params={"type": "concert"}, headers=tg(admin.telegram_id))).json()["items"]
    assert len(journal) >= 6


async def test_names_for_the_dsvr_list_are_asked_from_whoever_lacks_them(client, session, make_user, make_band, freeze_now):
    freeze_now(NOW)
    admin, leader, drummer, nameless, band = await _club(session, make_user, make_band)
    concert_id = await _create(client, admin)
    number = {"band_id": band.id, "title": "Огни", "video": "https://youtu.be/c", "member_ids": [drummer.telegram_id, nameless.telegram_id]}
    await client.post(f"{API}/concerts/{concert_id}/applications", json=number, headers=tg(drummer.telegram_id))

    assert (await client.post(f"{API}/concerts/{concert_id}/ask-names", headers=tg(leader.telegram_id))).status_code == 403
    assert (await client.post(f"{API}/concerts/{concert_id}/ask-names", headers=tg(admin.telegram_id))).json() == {"told": 1}
    assert "имя и фамилия" in (await _notices(session, nameless))[0]


async def test_a_non_member_cannot_submit_for_a_band(client, session, make_user, make_band, freeze_now):
    freeze_now(NOW)
    admin, leader, drummer, nameless, band = await _club(session, make_user, make_band)
    stranger = await make_user()
    concert_id = await _create(client, admin)
    body = {"band_id": band.id, "title": "Чужой", "video": "https://youtu.be/x", "member_ids": [leader.telegram_id]}
    response = await client.post(f"{API}/concerts/{concert_id}/applications", json=body, headers=tg(stranger.telegram_id))
    assert response.json()["code"] == "not_band_member"
    assert (await client.get(f"{API}/concerts", headers=tg((await make_user(status="pending")).telegram_id))).status_code == 403
    assert (await client.get(f"{API}/concerts")).status_code == 401


async def test_history_keeps_own_events_and_photos(client, session, make_user, freeze_now):
    freeze_now(NOW)
    member = await make_user()
    other = await make_user()
    future = await client.post(f"{API}/history", json={"title": "Завтра", "date": "2026-12-09"}, headers=tg(member.telegram_id))
    assert future.json()["code"] == "event_future"
    created = await client.post(f"{API}/history", json={"title": "День студента", "date": "2026-11-01", "location": "Главный корпус",
                                                        "role": "вокал", "photos": [JPEG]}, headers=tg(member.telegram_id))
    assert created.status_code == 200
    history = (await client.get(f"{API}/concerts", headers=tg(member.telegram_id))).json()["history"]
    assert [(h["event_title"], h["source"], len(h["photos"])) for h in history] == [("День студента", "own", 1)]
    key = history[0]["key"]

    assert (await client.post(f"{API}/history/photos", json={"key": key, "photos": [JPEG]}, headers=tg(other.telegram_id))).json()["code"] == "history_not_found"
    fake = "data:image/png;base64," + base64.b64encode(b"not an image").decode()
    assert (await client.post(f"{API}/history/photos", json={"key": key, "photos": [fake]}, headers=tg(member.telegram_id))).json()["code"] == "not_photo"
    assert (await client.post(f"{API}/history/photos", json={"key": key, "photos": [JPEG, JPEG]}, headers=tg(member.telegram_id))).json() == {"added": 2}

    photos = (await client.get(f"{API}/concerts", headers=tg(member.telegram_id))).json()["history"][0]["photos"]
    assert len(photos) == 3
    image = await client.get(photos[0])
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg" and image.content.startswith(b"\xff\xd8")
    assert (await client.get("/webapp/photos/nope")).status_code == 404


async def test_old_bot_applications_still_read_in_the_history(client, session, make_user, make_band, freeze_now):
    """Numbers made before the selection stage exist (passed ones of a closed event) show up as club concerts."""
    freeze_now(NOW)
    admin = await make_user(role="admin")
    owner = await make_user()
    band = await make_band(owner, "Old band")
    event = models.Event(title="Past concert", event_date=TODAY - timedelta(days=1), created_by_id=admin.id, status="closed", stage="published")
    session.add(event)
    await session.flush()
    application = models.EventApplication(event_id=event.id, band_id=band.id, submitted_by_id=owner.id, status="passed")
    session.add(application)
    await session.flush()
    session.add(models.EventApplicationMember(application_id=application.id, user_id=owner.id, instrument_role="Drums"))
    await session.commit()

    body = (await client.get(f"{API}/concerts", headers=tg(owner.telegram_id))).json()
    assert body["upcoming"] == []
    assert [(h["event_title"], h["band_name"], h["source"]) for h in body["history"]] == [("Past concert", "Old band", "club")]


async def test_deleting_a_band_keeps_its_past_concerts_in_the_history(client, session, make_user, make_band, freeze_now):
    from app.services import bands

    freeze_now(NOW)
    admin, leader, drummer, nameless, band = await _club(session, make_user, make_band)
    upcoming_id = await _create(client, admin)
    number = {"band_id": band.id, "title": "Огни", "video": "https://youtu.be/c", "member_ids": [drummer.telegram_id]}
    await client.post(f"{API}/concerts/{upcoming_id}/applications", json=number, headers=tg(drummer.telegram_id))
    past = models.Event(title="Осенний", event_date=TODAY - timedelta(days=10), created_by_id=admin.id, status="closed", stage="order")
    session.add(past)
    await session.flush()
    played = models.EventApplication(event_id=past.id, band_id=band.id, submitted_by_id=leader.id, song_title="Снежная", status="passed")
    session.add(played)
    await session.flush()
    session.add(models.EventApplicationMember(application_id=played.id, user_id=drummer.id, instrument_role="барабаны"))
    await session.commit()
    await client.post(f"{API}/history/photos", json={"key": f"club|{played.id}", "photos": [JPEG]}, headers=tg(drummer.telegram_id))

    await bands.delete_band(session, band.id, leader.telegram_id)

    body = (await client.get(f"{API}/concerts", headers=tg(drummer.telegram_id))).json()
    assert body["applications"] == []
    assert [(h["event_title"], h["band_name"], len(h["photos"])) for h in body["history"]] == [("Осенний", "Синий аккорд", 1)]
