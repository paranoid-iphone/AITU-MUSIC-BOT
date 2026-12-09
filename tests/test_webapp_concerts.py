from datetime import date, datetime, time, timedelta

from app.db import models
from app.services import events
from tests.test_webapp import client, tg  # noqa: F401


async def test_concerts_show_upcoming_events_and_only_the_viewers_records(client, session, make_user, make_band, monkeypatch):
    from app.api.routes import webapp

    today = date(2026, 12, 8)

    monkeypatch.setattr(webapp, "now_local", lambda: datetime.combine(today, time()))
    admin = await make_user(role="admin")
    owner = await make_user()
    viewer = await make_user()
    pending = await make_user(status="pending")
    band = await make_band(owner, "Private band")
    member = models.BandMember(band_id=band.id, user_id=viewer.id, instrument_role="Bass")
    session.add(member)
    await session.commit()
    for title, day, deadline in (
        ("Past concert", today - timedelta(days=1), None),
        ("Open concert", today, today),
        ("Deadline passed", today + timedelta(days=1), today - timedelta(days=1)),
    ):
        event = models.Event(title=title, event_date=day, submission_deadline=deadline, created_by_id=admin.id)
        session.add(event)
        await session.flush()
        if deadline != today - timedelta(days=1):
            application = models.EventApplication(event_id=event.id, band_id=band.id, submitted_by_id=owner.id)
            session.add(application)
            await session.flush()
            session.add_all([
                models.EventApplicationMember(application_id=application.id, user_id=viewer.id, instrument_role="Bass"),
                models.EventApplicationMember(application_id=application.id, user_id=owner.id, instrument_role="Drums"),
            ])
    await session.commit()
    await events.create_personal_event_history(session, owner.telegram_id, title="Private entry", event_date=today, role_at_event="Vocal")

    path = "/webapp/api/concerts"
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers=tg(pending.telegram_id))).status_code == 403

    response = await client.get(path, headers=tg(viewer.telegram_id))
    assert response.status_code == 200
    body = response.json()
    assert [(item["title"], item["accepts_applications"]) for item in body["upcoming"]] == [
        ("Open concert", True), ("Deadline passed", False),
    ]
    assert body["applications"] == []
    assert body["history"] == [{
        "event_title": "Past concert", "event_date": "2026-12-07", "event_location": None,
        "band_name": "Private band", "song_title": None, "instrument_role": "Bass", "source": "application",
    }]

    owner_response = await client.get(path, headers=tg(owner.telegram_id))
    assert owner_response.status_code == 200
    own = owner_response.json()
    assert own["applications"] == [{
        "event_title": "Open concert", "event_date": "2026-12-08", "band_name": "Private band", "song_title": None,
    }]
    assert [(item["event_title"], item["source"]) for item in own["history"]] == [
        ("Private entry", "personal"), ("Past concert", "application"),
    ]
