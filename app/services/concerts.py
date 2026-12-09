"""Club concerts in the Mini App: numbers with a video, selection, the list of who passed, the running order, the dress
rehearsal and each person's performance history (with photos).

A concert is an `Event`; a number is an `EventApplication` (a band's, or a solo one without a band) whose people are
its `EventApplicationMember`s. The stages go applications → review → published → order; a concert whose date has
passed reads as `done`. Admins are the holders of `events.manage`. Every message goes through `notices.tell` in the
recipient's language (keys `concert.*`); every admin step is written to the action journal as `event.*`.
"""
import base64
import binascii
import re
import secrets
from datetime import date, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.timezone import now_local
from app.db.models import (
    Band,
    BandMember,
    ConcertStage,
    Event,
    EventApplication,
    EventApplicationMember,
    EventStatus,
    HistoryPhoto,
    NumberStatus,
    PersonalEventHistory,
    User,
    UserStatus,
)
from app.services import notices
from app.services.audit import log_action
from app.services.errors import ConflictError, ForbiddenError, NotFoundError
from app.services.outbox import commit_and_publish
from app.services.permissions import has_permission, require_permission
from app.services.schedule_history import display_name
from app.services.users import require_approved

STAGES = [stage.value for stage in ConcertStage]
CATEGORIES = ("вокал", "гитара", "бас", "барабаны", "клавишные")
DEFAULT_LIMITS = {"вокал": 2, "гитара": 2, "бас": 2, "барабаны": 0, "клавишные": 0}
SOLO_ROLE = "вокал"
UNDECIDED = (NumberStatus.SUBMITTED.value, NumberStatus.REVIEW.value)
DECISIONS = (NumberStatus.PASSED.value, NumberStatus.REWORK.value, NumberStatus.REJECTED.value)
PHOTOS_PER_ROW = 12
PHOTO_MAX_BYTES = 3 * 1024 * 1024
PHOTO_TYPES = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG", "image/webp": b"RIFF", "image/gif": b"GIF8"}
DATA_URL = re.compile(r"^data:(?P<type>image/[a-z]+);base64,(?P<data>.+)$", re.S)
NAME_PART = re.compile(r"^[^\W\d_]+(-[^\W\d_]+)*$")


def category(role: str | None) -> str:
    """The instrument a number's limit counts: the role a person plays, reduced to one of `CATEGORIES`."""
    value = (role or "").lower()
    if "вокал" in value or "vocal" in value:
        return "вокал"
    if "бас" in value or "bass" in value:  # before guitars: «бас-гитара» is a bass
        return "бас"
    if "гитар" in value or "guitar" in value:
        return "гитара"
    if "барабан" in value or "перкус" in value or "drum" in value:
        return "барабаны"
    if "клавиш" in value or "синт" in value or "key" in value or "piano" in value:
        return "клавишные"
    return "другое"


def has_full_name(user: User) -> bool:
    """The list for ДСВР needs a first and last name written in letters."""
    parts = [user.first_name or "", user.last_name or ""]
    return all(part and part[:1].isupper() and NAME_PART.match(part) for part in parts)


def stage_of(event: Event, today: date) -> str:
    return ConcertStage.DONE.value if event.event_date < today else event.stage


def _at(stage: str, step: ConcertStage) -> bool:
    return STAGES.index(stage) >= STAGES.index(step.value)


def _hm(value: time | None) -> str | None:
    return value.strftime("%H:%M") if value else None


def _short(value: date) -> str:
    return value.strftime("%d.%m")


def _limits(event: Event) -> dict:
    stored = event.limits or {}
    return {key: int(stored.get(key, 0) or 0) for key in CATEGORIES}


def _person(user: User) -> dict:
    return {
        "id": user.telegram_id,
        "telegram_id": user.telegram_id,
        "name": display_name(user),
        "telegram_username": user.telegram_username,
        "study_group": user.study_group or "",
    }


def _in_number(application: EventApplication, user: User) -> bool:
    return any(member.user_id == user.id for member in application.members)


def _people_users(application: EventApplication) -> list[User]:
    return [member.user for member in application.members if member.user.status == UserStatus.APPROVED.value]


def application_row(application: EventApplication) -> dict:
    return {
        "id": application.id,
        "title": application.song_title or "",
        "band_name": application.band_name,
        "band_id": application.band_id,
        "by": display_name(application.submitted_by),
        "status": application.status,
        "comment": application.comment or "",
        "video": application.video or "",
        "people": [
            {
                **_person(member.user),
                "role": member.instrument_role,
                "category": category(member.instrument_role),
                "full_name": has_full_name(member.user),
            }
            for member in application.members
        ],
    }


def _ordered_passed(event: Event) -> list[EventApplication]:
    passed = {item.id: item for item in event.applications if item.status == NumberStatus.PASSED.value}
    order = [passed.pop(item_id) for item_id in (event.running_order or []) if item_id in passed]
    return order + sorted(passed.values(), key=lambda item: item.id)


def loads(event: Event) -> dict:
    """How many numbers of the concert each person already plays in, per instrument (rejected numbers do not count)."""
    result: dict[str, int] = {}
    for application in event.applications:
        if application.status == NumberStatus.REJECTED.value:
            continue
        for member in application.members:
            key = f"{member.user.telegram_id}|{category(member.instrument_role)}"
            result[key] = result.get(key, 0) + 1
    return result


def _accepts(event: Event, today: date) -> bool:
    return (
        stage_of(event, today) == ConcertStage.APPLICATIONS.value
        and (event.submission_deadline is None or today <= event.submission_deadline)
    )


def summary(event: Event, viewer: User, today: date) -> dict:
    mine = [item for item in event.applications if _in_number(item, viewer)]
    return {
        "id": event.id,
        "title": event.title,
        "date": event.event_date.isoformat(),
        "time": _hm(event.start_time) or "",
        "location": event.location or "",
        "deadline": event.submission_deadline.isoformat() if event.submission_deadline else None,
        "dress": event.dress_date.isoformat() if event.dress_date else None,
        "dress_from": _hm(event.dress_from),
        "dress_to": _hm(event.dress_to),
        "stage": stage_of(event, today),
        "limits": _limits(event),
        "order": list(event.running_order or []),
        "accepts": _accepts(event, today),
        "numbers": len(event.applications),
        "my_numbers": [{"title": item.song_title or "", "status": item.status} for item in sorted(mine, key=lambda a: a.id)],
    }


def _event_options():
    return (
        selectinload(Event.applications).selectinload(EventApplication.members).selectinload(EventApplicationMember.user),
        selectinload(Event.applications).selectinload(EventApplication.band),
        selectinload(Event.applications).selectinload(EventApplication.submitted_by),
    )


async def _event(session: AsyncSession, event_id: int) -> Event:
    # populate_existing: a number added earlier in the same session must show in `applications`
    event = await session.scalar(select(Event).where(Event.id == event_id).options(*_event_options()).execution_options(populate_existing=True))
    if event is None:
        raise NotFoundError("Concert not found")
    return event


async def is_admin(session: AsyncSession, user: User) -> bool:
    return await has_permission(session, user, "events.manage")


async def _admin(session: AsyncSession, viewer: User) -> None:
    require_approved(viewer)
    await require_permission(session, viewer, "events.manage")


async def _my_bands(session: AsyncSession, viewer: User) -> list[dict]:
    bands = (
        await session.scalars(
            select(Band)
            .join(BandMember, BandMember.band_id == Band.id)
            .where(BandMember.user_id == viewer.id)
            .options(selectinload(Band.members).selectinload(BandMember.user))
            .order_by(Band.name)
        )
    ).unique()
    return [
        {
            "id": band.id,
            "name": band.name,
            "members": [
                {
                    **_person(member.user),
                    "role": member.instrument_role,
                    "category": category(member.instrument_role),
                    "is_me": member.user_id == viewer.id,
                }
                for member in band.members
                if member.user.status == UserStatus.APPROVED.value
            ],
        }
        for band in bands
    ]


# ---------- reading ----------


async def overview(session: AsyncSession, viewer: User) -> dict:
    """The Concerts screen: upcoming concerts, the viewer's numbers in them, and the viewer's history."""
    today = now_local().date()
    events = (
        await session.scalars(select(Event).where(Event.event_date >= today).options(*_event_options()).order_by(Event.event_date, Event.id))
    ).unique()
    upcoming, numbers = [], []
    for event in events:
        upcoming.append(summary(event, viewer, today))
        for application in sorted(event.applications, key=lambda item: item.id):
            if _in_number(application, viewer):
                numbers.append(
                    {**application_row(application), "concert_id": event.id, "concert_title": event.title, "concert_date": event.event_date.isoformat()}
                )
    return {"upcoming": upcoming, "applications": numbers, "history": await history(session, viewer, today)}


async def detail(session: AsyncSession, viewer: User, event_id: int) -> dict:
    today = now_local().date()
    event = await _event(session, event_id)
    admin = await is_admin(session, viewer)
    stage = stage_of(event, today)
    numbers = sorted(event.applications, key=lambda item: item.id)
    visible = numbers if admin else [item for item in numbers if _in_number(item, viewer)]
    program = [{**application_row(item), "mine": _in_number(item, viewer)} for item in _ordered_passed(event)] if _at(stage, ConcertStage.PUBLISHED) else []
    return {
        **summary(event, viewer, today),
        "applications": [application_row(item) for item in visible],
        "program": program,
        "order_published": _at(stage, ConcertStage.ORDER),
        "loads": loads(event),
        "my_bands": await _my_bands(session, viewer),
        "me": _person(viewer),
    }


async def today_dress(session: AsyncSession, viewer: User | None) -> list[dict]:
    """Concerts with a dress rehearsal today and a list of who passed: the banner over the schedule."""
    if viewer is None or viewer.status != UserStatus.APPROVED.value:
        return []
    today = now_local().date()
    events = (
        await session.scalars(
            select(Event).where(Event.dress_date == today, Event.stage.in_([ConcertStage.PUBLISHED.value, ConcertStage.ORDER.value])).options(*_event_options())
        )
    ).unique()
    items = []
    for event in events:
        program = [{**application_row(item), "mine": _in_number(item, viewer)} for item in _ordered_passed(event)]
        if program:
            items.append(
                {
                    "id": event.id,
                    "title": event.title,
                    "time": f"{_hm(event.dress_from)}–{_hm(event.dress_to)}",
                    "location": event.location or "",
                    "program": program,
                }
            )
    return items


async def band_numbers(session: AsyncSession, band_id: int) -> list[dict]:
    """A band's numbers in upcoming concerts, for the band's card."""
    today = now_local().date()
    rows = (
        await session.scalars(
            select(EventApplication)
            .join(Event, Event.id == EventApplication.event_id)
            .where(EventApplication.band_id == band_id, Event.event_date >= today, EventApplication.status != NumberStatus.REJECTED.value)
            .options(selectinload(EventApplication.event), selectinload(EventApplication.members))
            .order_by(Event.event_date, EventApplication.id)
        )
    ).unique()
    return [
        {
            "concert_id": row.event_id,
            "title": row.event.title,
            "date": row.event.event_date.isoformat(),
            "number": row.song_title or "",
            "people": len(row.members),
            "status": row.status,
        }
        for row in rows
    ]


def photo_url(photo: HistoryPhoto) -> str:
    return f"/webapp/photos/{photo.token}"


async def history(session: AsyncSession, viewer: User, today: date | None = None) -> list[dict]:
    """The viewer's performances: club concerts they passed into (once the date is past) and the events they added."""
    today = today or now_local().date()
    photos = list(await session.scalars(select(HistoryPhoto).where(HistoryPhoto.user_id == viewer.id).order_by(HistoryPhoto.id)))
    rows = []
    seats = await session.scalars(
        select(EventApplicationMember)
        .join(EventApplication, EventApplication.id == EventApplicationMember.application_id)
        .join(Event, Event.id == EventApplication.event_id)
        .where(EventApplicationMember.user_id == viewer.id, EventApplication.status == NumberStatus.PASSED.value, Event.event_date < today)
        .options(selectinload(EventApplicationMember.application).selectinload(EventApplication.event),
                 selectinload(EventApplicationMember.application).selectinload(EventApplication.band))
    )
    for seat in seats:
        application = seat.application
        rows.append(
            {
                "key": f"club|{application.id}",
                "event_title": application.event.title,
                "event_date": application.event.event_date.isoformat(),
                "event_location": application.event.location,
                "band_name": application.band_name,
                "song_title": application.song_title,
                "instrument_role": seat.instrument_role,
                "source": "club",
                "photos": [photo_url(p) for p in photos if p.application_id == application.id],
            }
        )
    records = await session.scalars(select(PersonalEventHistory).where(PersonalEventHistory.user_id == viewer.id))
    for record in records:
        rows.append(
            {
                "key": f"own|{record.id}",
                "event_title": record.title,
                "event_date": record.event_date.isoformat(),
                "event_location": record.location,
                "band_name": None,
                "song_title": None,
                "instrument_role": record.role_at_event or None,
                "source": "own",
                "photos": [photo_url(p) for p in photos if p.record_id == record.id],
            }
        )
    return sorted(rows, key=lambda row: row["event_date"], reverse=True)


# ---------- messages ----------


def _text(user: User, key: str, **params) -> str:
    from app.bot.i18n import t

    return t(user.language, f"concert.{key}").format(**params)


def _dress_when(event: Event) -> str:
    return f"{_short(event.dress_date)}, {_hm(event.dress_from)}–{_hm(event.dress_to)}"


def _decision_text(user: User, event: Event, application: EventApplication) -> str:
    title, concert = application.song_title or "", event.title
    if application.status == NumberStatus.PASSED.value:
        dress = _text(user, "dress_known", when=_dress_when(event)) if event.dress_date else _text(user, "dress_later")
        return _text(user, "passed", title=title, concert=concert, dress=dress)
    comment = _text(user, "comment", comment=application.comment) if application.comment else ""
    key = "rework" if application.status == NumberStatus.REWORK.value else "rejected"
    return _text(user, key, title=title, concert=concert, comment=comment)


def _place_text(user: User, event: Event, order: list[EventApplication], index: int) -> str:
    after = _text(user, "after", prev=order[index - 1].song_title or "") if index else _text(user, "opens")
    when = f" {_short(event.dress_date)}" if event.dress_date else ""
    return _text(user, "place", concert=event.title, when=when, title=order[index].song_title or "", n=index + 1, after=after)


def _tell_number(session: AsyncSession, application: EventApplication, text_for) -> int:
    told = 0
    for user in _people_users(application):
        notices.tell(session, user, text_for(user))
        told += 1
    return told


# ---------- members ----------


def _require_video(video: str) -> str:
    video = (video or "").strip()
    if not video:
        raise ConflictError("Add a link to the video")
    if len(video) > 500:
        raise ConflictError("The video link is too long")
    return video


async def submit_number(
    session: AsyncSession,
    viewer: User,
    event_id: int,
    band_id: int | None,
    title: str,
    video: str,
    member_ids: list[int],
    role: str | None = None,
) -> EventApplication:
    """A number for a concert that still takes them: a band's (the people chosen from its members) or a solo one."""
    require_approved(viewer)
    today = now_local().date()
    event = await _event(session, event_id)
    if not _accepts(event, today):
        raise ConflictError("Applications for this event are closed")
    title = (title or "").strip()
    if not title:
        raise ConflictError("Name the number")
    video = _require_video(video)
    band = None
    if band_id is None:
        people = [(viewer, (role or SOLO_ROLE).strip() or SOLO_ROLE)]
    else:
        band = await session.scalar(select(Band).where(Band.id == band_id).options(selectinload(Band.members).selectinload(BandMember.user)))
        if band is None:
            raise NotFoundError("Band not found")
        if not any(member.user_id == viewer.id for member in band.members):
            raise ForbiddenError("You are not a member of this band")
        chosen = set(member_ids)
        people = [
            (member.user, member.instrument_role)
            for member in band.members
            if member.user.telegram_id in chosen and member.user.status == UserStatus.APPROVED.value
        ]
        if not people:
            raise ConflictError("Choose at least one member")
    limits, used = _limits(event), loads(event)
    over = [
        user for user, played in people
        if limits.get(category(played)) and used.get(f"{user.telegram_id}|{category(played)}", 0) >= limits[category(played)]
    ]
    if over:
        raise ConflictError(f"Number limit exceeded: {', '.join(display_name(user) for user in over)}")
    application = EventApplication(
        event_id=event.id, band_id=band.id if band else None, submitted_by_id=viewer.id, song_title=title[:150], video=video,
        status=NumberStatus.SUBMITTED.value,
    )
    session.add(application)
    await session.flush()
    for user, played in people:
        session.add(EventApplicationMember(application_id=application.id, user_id=user.id, instrument_role=played[:80]))
    await log_action(
        session, viewer.id, "event.application.submit", "event_application", application.id,
        f"Подал(а) номер «{title}» на «{event.title}»" + (f" ({band.name})" if band else " (сольно)"),
    )
    await commit_and_publish(session)
    _request_sheet_sync()
    return application


async def resubmit(session: AsyncSession, viewer: User, event_id: int, application_id: int, video: str) -> None:
    """A number sent back for rework gets a new video and returns to the selection."""
    require_approved(viewer)
    event = await _event(session, event_id)
    application = next((item for item in event.applications if item.id == application_id), None)
    if application is None or not (_in_number(application, viewer) or application.submitted_by_id == viewer.id):
        raise NotFoundError("Application not found")
    if application.status != NumberStatus.REWORK.value or stage_of(event, now_local().date()) != ConcertStage.REVIEW.value:
        raise ConflictError("This number cannot be sent again now")
    application.video = _require_video(video)
    application.status = NumberStatus.REVIEW.value
    application.comment = None
    await log_action(
        session, viewer.id, "event.application.resubmit", "event_application", application.id,
        f"Прислал(а) новое видео: «{application.song_title}» на «{event.title}»",
    )
    await commit_and_publish(session)


async def add_record(session: AsyncSession, viewer: User, title: str, day: date, location: str | None, role: str | None, photos: list[str]) -> None:
    """An event the person played at outside the club's concerts (for the social GPA), with photos."""
    require_approved(viewer)
    title = (title or "").strip()
    if not title:
        raise ConflictError("Name the event")
    if day > now_local().date():
        raise ConflictError("The event must already have happened")
    record = PersonalEventHistory(user_id=viewer.id, title=title[:150], event_date=day, location=(location or "").strip()[:150] or None,
                                  role_at_event=(role or "").strip()[:100])
    session.add(record)
    await session.flush()
    _store_photos(session, viewer, photos, record_id=record.id, already=0)
    await session.commit()


async def add_photos(session: AsyncSession, viewer: User, key: str, photos: list[str]) -> int:
    require_approved(viewer)
    kind, _, raw_id = (key or "").partition("|")
    if not raw_id.isdigit():
        raise NotFoundError("History entry not found")
    target = int(raw_id)
    if kind == "club":
        seat = await session.scalar(
            select(EventApplicationMember).where(EventApplicationMember.application_id == target, EventApplicationMember.user_id == viewer.id)
        )
        if seat is None:
            raise NotFoundError("History entry not found")
        field = {"application_id": target}
    elif kind == "own":
        record = await session.get(PersonalEventHistory, target)
        if record is None or record.user_id != viewer.id:
            raise NotFoundError("History entry not found")
        field = {"record_id": target}
    else:
        raise NotFoundError("History entry not found")
    column = HistoryPhoto.application_id if kind == "club" else HistoryPhoto.record_id
    already = len(list(await session.scalars(select(HistoryPhoto.id).where(HistoryPhoto.user_id == viewer.id, column == target))))
    added = _store_photos(session, viewer, photos, already=already, **field)
    await session.commit()
    return added


def _store_photos(session: AsyncSession, viewer: User, photos: list[str], already: int, **target) -> int:
    if already + len(photos) > PHOTOS_PER_ROW:
        raise ConflictError(f"At most {PHOTOS_PER_ROW} photos per performance")
    for item in photos:
        match = DATA_URL.match(item or "")
        if match is None or match["type"] not in PHOTO_TYPES:
            raise ConflictError("This file is not a photo")
        try:
            data = base64.b64decode(match["data"], validate=True)
        except (binascii.Error, ValueError):
            raise ConflictError("This file is not a photo") from None
        if not data.startswith(PHOTO_TYPES[match["type"]]):
            raise ConflictError("This file is not a photo")
        if len(data) > PHOTO_MAX_BYTES:
            raise ConflictError("The photo is too large")
        session.add(HistoryPhoto(token=secrets.token_urlsafe(24), user_id=viewer.id, content_type=match["type"], data=data, **target))
    return len(photos)


async def photo(session: AsyncSession, token: str) -> HistoryPhoto:
    item = await session.scalar(select(HistoryPhoto).where(HistoryPhoto.token == token))
    if item is None:
        raise NotFoundError("Photo not found")
    return item


# ---------- admins ----------


def _check_dress(day: date, start: time | None, dress: date, dress_from: time, dress_to: time, deadline: date | None) -> None:
    if dress_from >= dress_to:
        raise ConflictError("Start time must be earlier than end time")
    if dress > day or (deadline is not None and dress <= deadline):
        raise ConflictError("The dates go in order: applications, dress rehearsal, concert")
    if dress == day and start is not None and dress_to > start:
        raise ConflictError("The dress rehearsal must end before the concert starts")


async def create_concert(
    session: AsyncSession,
    viewer: User,
    title: str,
    day: date,
    start: time,
    location: str | None,
    deadline: date,
    dress: date | None,
    dress_from: time | None,
    dress_to: time | None,
    limits: dict | None,
) -> Event:
    await _admin(session, viewer)
    title = (title or "").strip()
    if not title:
        raise ConflictError("Name the concert")
    if day < now_local().date():
        raise ConflictError("The concert date has passed")
    if not deadline < day:
        raise ConflictError("The dates go in order: applications, dress rehearsal, concert")
    if dress is not None:
        if dress_from is None or dress_to is None:
            raise ConflictError("Set the dress rehearsal time")
        _check_dress(day, start, dress, dress_from, dress_to, deadline)
    clean = {key: max(0, min(9, int((limits or DEFAULT_LIMITS).get(key, 0) or 0))) for key in CATEGORIES}
    event = Event(
        title=title[:150], event_date=day, start_time=start, location=(location or "").strip()[:150] or None, submission_deadline=deadline,
        dress_date=dress, dress_from=dress_from if dress else None, dress_to=dress_to if dress else None,
        status=EventStatus.OPEN.value, stage=ConcertStage.APPLICATIONS.value, limits=clean, running_order=[], created_by_id=viewer.id,
    )
    session.add(event)
    await session.flush()
    await log_action(session, viewer.id, "event.create", "event", event.id, f"Создал(а) концерт «{event.title}» на {_short(day)}")
    await session.commit()
    _request_sheet_sync()
    return event


async def _admin_event(session: AsyncSession, viewer: User, event_id: int, *stages: ConcertStage) -> Event:
    await _admin(session, viewer)
    event = await _event(session, event_id)
    if stages and stage_of(event, now_local().date()) not in {stage.value for stage in stages}:
        raise ConflictError("Not possible at this stage of the concert")
    return event


async def start_review(session: AsyncSession, viewer: User, event_id: int) -> None:
    """Close the applications: every submitted number goes to the selection."""
    event = await _admin_event(session, viewer, event_id, ConcertStage.APPLICATIONS)
    event.stage = ConcertStage.REVIEW.value
    event.status = EventStatus.CLOSED.value  # the bot's application flow reads the old status
    for application in event.applications:
        if application.status == NumberStatus.SUBMITTED.value:
            application.status = NumberStatus.REVIEW.value
    await log_action(session, viewer.id, "event.review", "event", event.id, f"Закрыл(а) приём номеров: «{event.title}»")
    await session.commit()


async def decide(session: AsyncSession, viewer: User, event_id: int, application_id: int, status: str, comment: str | None) -> None:
    if status not in DECISIONS:
        raise ConflictError("Unknown decision")
    event = await _admin_event(session, viewer, event_id, ConcertStage.REVIEW)
    application = next((item for item in event.applications if item.id == application_id), None)
    if application is None:
        raise NotFoundError("Application not found")
    application.status = status
    application.comment = (comment or "").strip()[:300] or None
    await session.commit()


async def publish(session: AsyncSession, viewer: User, event_id: int) -> int:
    """Publish the list of who passed: every person of every number gets the decision. Returns how many were told."""
    event = await _admin_event(session, viewer, event_id, ConcertStage.REVIEW)
    if any(item.status in UNDECIDED for item in event.applications):
        raise ConflictError("Decide on every number first")
    event.stage = ConcertStage.PUBLISHED.value
    event.running_order = [item.id for item in sorted(event.applications, key=lambda a: a.id) if item.status == NumberStatus.PASSED.value]
    told = 0
    for application in event.applications:
        told += _tell_number(session, application, lambda user, a=application: _decision_text(user, event, a))
    passed = len(event.running_order)
    await log_action(
        session, viewer.id, "event.publish", "event", event.id,
        f"Опубликовал(а) список прошедших: «{event.title}», прошли {passed} из {len(event.applications)}",
    )
    await commit_and_publish(session)
    return told


async def set_order(session: AsyncSession, viewer: User, event_id: int, ids: list[int]) -> None:
    event = await _admin_event(session, viewer, event_id, ConcertStage.PUBLISHED, ConcertStage.ORDER)
    passed = {item.id for item in event.applications if item.status == NumberStatus.PASSED.value}
    if len(ids) != len(set(ids)) or set(ids) != passed:
        raise ConflictError("The order must list every number that passed")
    event.running_order = list(ids)
    await session.commit()


async def publish_order(session: AsyncSession, viewer: User, event_id: int) -> int:
    """Tell each number its place. The first time everyone hears; after that only the numbers whose place or
    predecessor changed. Returns how many people were told."""
    event = await _admin_event(session, viewer, event_id, ConcertStage.PUBLISHED, ConcertStage.ORDER)
    order = _ordered_passed(event)
    first = event.stage == ConcertStage.PUBLISHED.value
    before = list(event.announced_order or [])

    def neighbours(ids: list[int], index: int) -> tuple:
        return index, ids[index - 1] if index else None

    told = 0
    ids = [item.id for item in order]
    for index, application in enumerate(order):
        moved = application.id not in before or neighbours(before, before.index(application.id)) != neighbours(ids, index)
        if first or moved:
            told += _tell_number(session, application, lambda user, i=index: _place_text(user, event, order, i))
    event.stage = ConcertStage.ORDER.value
    event.running_order = ids
    event.announced_order = ids
    description = "Опубликовал(а) порядок номеров" if first else "Сообщил(а) об изменениях в порядке номеров"
    await log_action(session, viewer.id, "event.order", "event", event.id, f"{description}: «{event.title}»")
    await commit_and_publish(session)
    return told


async def set_dress(session: AsyncSession, viewer: User, event_id: int, dress: date, dress_from: time, dress_to: time) -> int:
    """Set or move the dress rehearsal; the people of the numbers that passed are told. Returns how many."""
    event = await _admin_event(session, viewer, event_id, ConcertStage.APPLICATIONS, ConcertStage.REVIEW, ConcertStage.PUBLISHED, ConcertStage.ORDER)
    if dress < now_local().date():
        raise ConflictError("The dress rehearsal date has passed")
    _check_dress(event.event_date, event.start_time, dress, dress_from, dress_to, None)
    moved = event.dress_date is not None
    event.dress_date, event.dress_from, event.dress_to = dress, dress_from, dress_to
    told = 0
    seen: set[int] = set()
    for application in event.applications:
        if application.status != NumberStatus.PASSED.value:
            continue
        for user in _people_users(application):
            if user.id in seen:
                continue
            seen.add(user.id)
            notices.tell(session, user, _text(user, "dress_moved" if moved else "dress_set", concert=event.title, when=_dress_when(event)))
            told += 1
    verb = "Перенёс(ла)" if moved else "Назначил(а)"
    await log_action(session, viewer.id, "event.dress", "event", event.id, f"{verb} генеральную «{event.title}» на {_dress_when(event)}")
    await commit_and_publish(session)
    return told


async def ask_for_full_names(session: AsyncSession, viewer: User, event_id: int) -> int:
    """The ДСВР list needs first and last names: the bot asks the people of the concert's numbers who lack them."""
    event = await _admin_event(session, viewer, event_id)
    source = _ordered_passed(event) if _at(stage_of(event, now_local().date()), ConcertStage.PUBLISHED) else event.applications
    told: dict[int, User] = {}
    for application in source:
        for user in _people_users(application):
            if not has_full_name(user):
                told[user.id] = user
    for user in told.values():
        notices.tell(session, user, _text(user, "full_name", concert=event.title))
    await commit_and_publish(session)
    return len(told)


def _request_sheet_sync() -> None:
    from app.services.sheets_sync import request_sync

    request_sync()

