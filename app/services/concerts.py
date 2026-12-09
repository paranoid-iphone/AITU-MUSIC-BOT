"""Mini App concert workflows over the existing event and participation records."""

from collections import Counter
from datetime import datetime, time
from io import BytesIO

from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from openpyxl.styles import PatternFill

from app.bot.i18n import t
from app.core.timezone import now_local
from app.db.models import Event, EventApplication, EventApplicationMember, User
from app.services import events, outbox
from app.services.audit import log_action
from app.services.errors import ConflictError, NotFoundError
from app.services.permissions import has_permission


def summary(event: Event) -> dict:
    return {
        "id": event.id, "title": event.title, "event_date": event.event_date,
        "start_time": event.concert_start, "location": event.location, "submission_deadline": event.submission_deadline,
        "stage": event.concert_stage or event.status, "limits": event.concert_limits or {},
        "dress_start": event.dress_start, "dress_end": event.dress_end,
    }


async def load(session: AsyncSession, concert_id: int, *, lock: bool = False) -> Event:
    query = select(Event).where(Event.id == concert_id).options(
        selectinload(Event.applications).selectinload(EventApplication.band),
        selectinload(Event.applications).selectinload(EventApplication.members).selectinload(EventApplicationMember.user),
    )
    if lock:
        query = query.with_for_update()
    event = await session.scalar(query)
    if event is None:
        raise NotFoundError("Concert not found")
    return event


def accepted(event: Event) -> list[EventApplication]:
    return [item for item in event.applications if item.decision == "accepted"]


def ordered(event: Event, *, draft: bool = False) -> list[dict]:
    applications = {item.id: item for item in accepted(event)}
    ids = event.draft_order if draft else event.published_order
    return [
        {"id": item.id, "song_title": item.song_title, "band_name": item.band.name}
        for key in ids or [] if (item := applications.get(key)) is not None
    ]


def is_mine(item: EventApplication, user: User) -> bool:
    return item.submitted_by_id == user.id or any(member.user_id == user.id for member in item.members)


def application(event: Event, item: EventApplication, staff: bool) -> dict:
    reveal = staff or event.concert_stage == "published" or item.decision == "revise"
    return {
        "id": item.id, "song_title": item.song_title, "band_name": item.band.name,
        "video_url": item.video_url, "decision": item.decision if reveal else None,
        "comment": item.decision_comment if reveal else None,
        "members": [{
            "telegram_id": m.user.telegram_id, "first_name": m.user.first_name, "last_name": m.user.last_name,
            "instrument": m.instrument_role, "study_group": m.user.study_group,
        } for m in item.members],
    }


def instrument_counts(event: Event) -> Counter:
    return Counter(
        (member.user_id, member.instrument_role)
        for item in event.applications if item.decision != "rejected"
        for member in item.members
    )


async def detail(session: AsyncSession, event: Event, user: User) -> dict:
    staff = await has_permission(session, user, "events.manage")
    mine = [item.id for item in event.applications if is_mine(item, user)]
    counts = instrument_counts(event)
    users = {member.user_id: member.user.telegram_id for item in event.applications for member in item.members}
    usage = {}
    for (user_id, instrument), count in counts.items():
        if staff or user_id == user.id:
            usage.setdefault(users[user_id], {})[instrument] = count
    return {
        **summary(event), "today": now_local().date(), "manage": staff, "my_applications": mine,
        "applications": [application(event, item, staff) for item in event.applications if staff or item.id in mine],
        "order": ordered(event), "draft_order": ordered(event, draft=True) if staff else [],
        "usage": usage,
    }


def numbered_item(event: Event, application_id: int) -> EventApplication:
    for item in event.applications:
        if item.id == application_id:
            return item
    raise NotFoundError("Application not found")


async def finish(session: AsyncSession, actor: User, event: Event, action: str) -> None:
    await log_action(session, actor.id, f"event.{action}", "event", event.id, event.title)
    await outbox.commit_and_publish(session)
    events._request_sheet_sync()


def notify(session: AsyncSession, event: Event, items: list[EventApplication], key: str) -> None:
    people = {member.user_id: member.user for item in items for member in item.members}
    for user in people.values():
        if user.status == "approved" and user.notifications_enabled:
            outbox.queue_notification(session, user.telegram_id, t(user.language, key).format(title=event.title), screen="concerts", language=user.language)


def set_order(event: Event, ids: list[int]) -> None:
    expected = {item.id for item in accepted(event)}
    if set(ids) != expected or len(ids) != len(expected):
        raise ConflictError("The order must contain each accepted number exactly once")
    event.draft_order = ids


def validate_dress(event: Event, start: datetime, end: datetime) -> None:
    concert_start = datetime.combine(event.event_date, event.concert_start or time.max)
    if start < now_local() or end > concert_start:
        raise ConflictError("The dress rehearsal must take place before the concert")


def require_stage(event: Event, stage: str) -> None:
    if event.concert_stage != stage:
        raise ConflictError("This action is unavailable at this concert stage")


def roster(event: Event) -> list[dict]:
    items = accepted(event) if event.concert_stage == "published" else event.applications
    data = {}
    for item in items:
        for member in item.members:
            user = member.user
            entry = data.setdefault(user.id, {
                "telegram_id": user.telegram_id, "first_name": user.first_name, "last_name": user.last_name,
                "study_group": user.study_group, "instruments": set(), "incomplete": not bool(user.first_name and user.last_name),
            })
            entry["instruments"].add(member.instrument_role)
    for entry in data.values():
        entry["instruments"] = sorted(entry["instruments"])
    return sorted(data.values(), key=lambda row: ((row["last_name"] or "").casefold(), (row["first_name"] or "").casefold()))


def roster_workbook(event: Event, language: str) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([t(language, f"webapp.concert.{key}") for key in ("full_name", "study_group", "instrument")])
    for person in roster(event):
        name = " ".join(filter(None, (person["last_name"], person["first_name"])))
        roles = ", ".join(t(language, f"webapp.instrument.{role}") for role in person["instruments"])
        sheet.append([name, person["study_group"] or "", roles])
        for cell in sheet[sheet.max_row]:
            cell.data_type = "s"
            if person["incomplete"]:
                cell.fill = PatternFill(fill_type="solid", fgColor="FFF1D6")
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
