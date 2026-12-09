"""JSON API of the Telegram Mini App. Authenticated by signed `initData`, not by the internal token."""
from datetime import date, time, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.webapp_auth import (
    WebAppIdentity,
    current_webapp_user,
    fresh_webapp_user,
    optional_webapp_user,
    webapp_identity,
)
from app.bot.i18n import load_locale
from app.core import bot_identity
from app.core.config import settings
from app.core.timezone import now_local
from app.db.models import Band, BandMember, EventStatus, Group, User
from app.db.session import get_session
from app.schemas.bands import (
    WebAppBandCreate,
    WebAppBandJoin,
    WebAppBandRename,
    WebAppMemberPick,
    WebAppMemberRole,
)
from app.schemas.bookings import (
    BookingRead,
    PriorityBookingResult,
    WebAppBookingCreate,
    WebAppBookingUpdate,
    WebAppPriorityCreate,
)
from app.schemas.move_requests import MoveRequestRead, WebAppMoveRequestCreate
from app.schemas.users import WebAppNotificationSettings
from app.schemas.waitlist import WebAppWaitlistJoin
from app.services import bands as band_service
from app.services import bookings as booking_service
from app.services import events as event_service
from app.services import move_requests as move_request_service
from app.services import waitlist as waitlist_service
from app.services import users as user_service
from app.services.errors import NotFoundError
from app.services import roles as role_service
from app.services.permissions import can_manage_band, holds_admin_role, permission_summary
from app.services.schedule_history import display_name

router = APIRouter(prefix="/webapp/api", tags=["webapp"])

SLOT_MINUTES = 30
LOCALE_NAMESPACE = "webapp."
LANGUAGES = ("ru", "en", "kz")
# Telegram client language codes that differ from the bot's own language codes.
TELEGRAM_LANGUAGE_ALIASES = {"kk": "kz"}


def _telegram_language(code: str | None) -> str:
    prefix = (code or "").lower()[:2]
    language = TELEGRAM_LANGUAGE_ALIASES.get(prefix, prefix)
    return language if language in LANGUAGES else settings.default_language


@router.get("/concerts")
async def concerts(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    today = now_local().date()
    today_iso = today.isoformat()
    upcoming = [
        {
            "title": event.title,
            "date": event.event_date.isoformat(),
            "location": event.location,
            "deadline": event.submission_deadline.isoformat() if event.submission_deadline else None,
            "accepts_applications": event.status == EventStatus.OPEN.value
            and (event.submission_deadline is None or today <= event.submission_deadline),
        }
        for event in reversed(await event_service.list_events(session))
        if event.event_date >= today
    ]
    application_fields = ("event_title", "event_date", "band_name", "song_title")
    applications = [
        {key: row[key] for key in application_fields}
        for row in await event_service.list_my_applications(session, user.telegram_id)
        if row["event_date"] >= today_iso
    ]
    history_fields = (*application_fields, "event_location", "instrument_role")
    history = [
        {**{key: row[key] for key in history_fields}, "source": "personal" if row["source"] == "personal" else "application"}
        for row in await event_service.list_user_event_history(session, user.telegram_id)
        if row["event_date"] < today_iso or row["source"] == "personal"
    ]
    return {"upcoming": upcoming, "applications": applications, "history": history}


BOOKER_KEYS = ("booker_tid", "booker_name", "booker_username", "contact_alt")


def _contacts(item: dict, visible: bool = True) -> dict:
    """The Mini App names the person who made a booking as its contact (no separate "responsible" role)."""
    row = {key: value for key, value in item.items() if key not in BOOKER_KEYS}
    if not visible:
        return {**row, "responsible_name": None, "responsible_username": None, "responsible_tid": None, "created_by_tid": None, "contact_alt": None}
    return {
        **row,
        "created_by": item["booker_name"],
        "created_by_tid": item["booker_tid"],
        "responsible_name": item["booker_name"],
        "responsible_username": item["booker_username"],
        "responsible_tid": item["booker_tid"],
        "contact_alt": item["contact_alt"],
    }


@router.get("/schedule")
async def schedule(
    session: AsyncSession = Depends(get_session),
    viewer: User | None = Depends(optional_webapp_user),
) -> dict:
    """The sliding 7-day window. The club clock (not the browser's) decides what "today" is."""
    now = now_local()
    rows = await booking_service.list_schedule(session, viewer)
    closures = await booking_service.list_day_closures(session)
    window_start, window_end = await booking_service.get_booking_window_minutes(session)
    contacts_visible = viewer is not None  # contact details are for approved members opening the app from Telegram
    own_ids = (
        {row["id"] for row in await _own_rows(session, viewer)} if contacts_visible else set()
    )
    rows = [_contacts(item, contacts_visible) for item in rows]
    bookings = [
        {
            **{key: value for key, value in item.items() if key != "created_by" or contacts_visible},
            "band_name": "Личная репетиция"
            if item["purpose"] == "personal" and item["band_name"].startswith("Личная репетиция")
            else item["band_name"],
            "owner_person": None,  # the public grid never names who holds a personal rehearsal
            "booking_date": item["booking_date"].isoformat(),
            "start_time": item["start_time"].isoformat(),
            "end_time": item["end_time"].isoformat(),
            **({"is_mine": item["id"] in own_ids} if contacts_visible else {}),
        }
        for item in rows
    ]
    days = [now.date() + timedelta(days=offset) for offset in range(booking_service.SCHEDULE_DAYS)]
    overrides = await booking_service.list_date_hours(session, days[0], days[-1])
    date_hours = {}
    for day, override in overrides.items():
        start, end = booking_service.effective_booking_window((window_start, window_end), override)
        date_hours[day.isoformat()] = {"start_minutes": start, "end_minutes": end}
    return {
        "date_hours": date_hours,
        "now": now.isoformat(timespec="minutes"),
        "today": now.date().isoformat(),
        "days": [{"date": day.isoformat(), "weekday": day.weekday()} for day in days],
        "slot_minutes": SLOT_MINUTES,
        "window_start_minutes": window_start,
        "window_end_minutes": window_end,
        "contacts_visible": contacts_visible,
        "bookings": bookings,
        "day_closures": [{**item, "date": item["date"].isoformat()} for item in closures],
        "free_slots": await _free_slots(session, days),
    }


async def _free_slots(session: AsyncSession, days: list[date]) -> dict[str, list[str]]:
    """Start times of bookable half-hour cells per day: the booking rules (past, closed days, hours) decide, not the page."""
    free = {}
    for day in days:
        slots = await booking_service.list_available_slots(session, day, SLOT_MINUTES)
        free[day.isoformat()] = [slot["start_time"].strftime("%H:%M") for slot in slots]
    return free


@router.get("/my-bands")
async def my_bands(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Bands the viewer can book for, and whether personal rehearsals are switched on."""
    bands = await band_service.list_user_bands(session, user.telegram_id)
    return {
        "bands": [
            {"id": band.id, "name": band.name, "group_title": band.group.title if band.group is not None else None}
            for band in bands
        ],
        "personal_enabled": await booking_service.personal_bookings_are_enabled(session),
    }


@router.get("/limits")
async def limits(
    band_id: int,
    target_date: date | None = Query(default=None, alias="date"),
    user: User = Depends(current_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Weekly and daily booking time left for one of the viewer's bands, and whether the viewer may book past it."""
    status = await booking_service.get_booking_limit_status(session, user.telegram_id, band_id, target_date)
    band = await session.get(Band, band_id)
    return {
        **status,
        "limit_minutes": status["weekly_limit_minutes"],
        "can_exceed": await booking_service.can_exceed_limit(session, user, band),
    }


@router.post("/bookings", response_model=BookingRead)
async def create_booking(
    payload: WebAppBookingCreate,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
):
    return await booking_service.create_booking(
        session,
        user.telegram_id,
        payload.band_id,
        payload.booking_date,
        payload.start_time,
        payload.end_time,
        payload.purpose,
        payload.song_title,
    )


async def _own_rows(session: AsyncSession, viewer: User) -> list[dict]:
    """The viewer's own rehearsals: their bands' and their personal ones. Club work (closures, staff time) is not "mine"."""
    rows = await booking_service.list_my_booking_rows(session, viewer.telegram_id)
    band_ids = set(await session.scalars(select(BandMember.band_id).where(BandMember.user_id == viewer.id)))
    return [row for row in rows if row["purpose"] != "staff" and (row["band_id"] is None or row["band_id"] in band_ids)]


@router.get("/my-bookings")
async def my_bookings(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """The viewer's upcoming bookings (made by them or by one of their bands), each with the right to change it."""
    rows = await _own_rows(session, user)
    return {"bookings": [{**_contacts(row), "booking_date": row["booking_date"].isoformat(), "is_mine": True} for row in rows]}


@router.patch("/bookings/{booking_id}", response_model=BookingRead)
async def update_booking(
    booking_id: int,
    payload: WebAppBookingUpdate,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
):
    return await booking_service.update_booking(
        session,
        user.telegram_id,
        booking_id,
        payload.booking_date,
        payload.start_time,
        payload.end_time,
        payload.purpose,
        payload.song_title,
        change_owner="band_id" in payload.model_fields_set,
        band_id=payload.band_id,
    )


@router.delete("/bookings/{booking_id}")
async def cancel_booking(
    booking_id: int,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await booking_service.delete_booking(session, user.telegram_id, booking_id)


@router.get("/priority/preview")
async def priority_preview(
    booking_date: date,
    start_time: time,
    end_time: time,
    user: User = Depends(current_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Bookings a DSVR/admin takeover of this time would cancel; nothing is changed."""
    return {
        "bookings": await booking_service.preview_priority_booking(session, user.telegram_id, booking_date, start_time, end_time)
    }


@router.post("/priority", response_model=PriorityBookingResult)
async def create_priority_booking(
    payload: WebAppPriorityCreate,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
):
    return await booking_service.create_priority_booking(
        session, user.telegram_id, payload.booking_date, payload.start_time, payload.end_time, payload.title
    )


def _move_row(row: dict) -> dict:
    return {
        **row,
        "booking_date": row["booking_date"].isoformat(),
        "start_time": row["start_time"].isoformat(),
        "end_time": row["end_time"].isoformat(),
        "proposed_date": row["proposed_date"].isoformat(),
        "proposed_start": row["proposed_start"].isoformat(),
        "proposed_end": row["proposed_end"].isoformat(),
        "expires_at": row["expires_at"].isoformat(timespec="minutes"),
    }


@router.get("/move-requests")
async def move_requests(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Open "please move" requests: those the viewer can answer and those they sent."""
    found = await move_request_service.list_for_user(session, user.telegram_id)
    return {key: [_move_row(row) for row in rows] for key, rows in found.items()}


@router.post("/move-requests", response_model=MoveRequestRead)
async def create_move_request(
    payload: WebAppMoveRequestCreate,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
):
    return await move_request_service.create_request(
        session, user.telegram_id, payload.booking_id, payload.proposed_date, payload.start_time, payload.end_time, payload.message
    )


@router.post("/move-requests/{request_id}/accept", response_model=MoveRequestRead)
async def accept_move_request(
    request_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)
):
    return await move_request_service.accept(session, user.telegram_id, request_id)


@router.post("/move-requests/{request_id}/decline", response_model=MoveRequestRead)
async def decline_move_request(
    request_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)
):
    return await move_request_service.decline(session, user.telegram_id, request_id)


@router.post("/move-requests/{request_id}/cancel", response_model=MoveRequestRead)
async def cancel_move_request(
    request_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)
):
    return await move_request_service.cancel(session, user.telegram_id, request_id)


@router.get("/waitlist")
async def waitlist(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """The viewer's waiting-list entries; `is_free` marks the ones that can be booked right now."""
    rows = await waitlist_service.list_for_user(session, user.telegram_id)
    return {
        "entries": [
            {
                **row,
                "booking_date": row["booking_date"].isoformat(),
                "start_time": row["start_time"].isoformat(),
                "end_time": row["end_time"].isoformat(),
            }
            for row in rows
        ]
    }


@router.post("/waitlist")
async def join_waitlist(
    payload: WebAppWaitlistJoin, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)
) -> dict:
    entry = await waitlist_service.join(
        session, user.telegram_id, payload.band_id, payload.booking_date, payload.start_time, payload.end_time
    )
    return {"id": entry.id}


@router.post("/waitlist/{entry_id}/leave")
async def leave_waitlist(
    entry_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)
) -> dict:
    await waitlist_service.leave(session, user.telegram_id, entry_id)
    return {"id": entry_id}


@router.post("/waitlist/{entry_id}/take", response_model=BookingRead)
async def take_waitlist(
    entry_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)
):
    return await waitlist_service.take(session, user.telegram_id, entry_id)


async def _band_payload(session: AsyncSession, viewer: User, band: Band, invite_visible: bool, schedule: list[dict]) -> dict:
    members = [
        {
            "id": member.id,
            "telegram_id": member.user.telegram_id,
            "name": display_name(member.user),
            "study_group": member.user.study_group,
            "telegram_username": member.user.telegram_username,
            "instrument_role": member.instrument_role,
            "is_owner": member.is_owner,
            "is_responsible": False,  # no separate "responsible" role: whoever booked answers for the rehearsal
            "is_me": member.user_id == viewer.id,
        }
        for member in sorted(band.members, key=lambda item: (not item.is_owner, item.id))
    ]
    leader = next((member.user for member in band.members if member.is_owner), None)
    mine = next((member for member in band.members if member.user_id == viewer.id), None)
    now = now_local()
    return {
        "id": band.id,
        "name": band.name,
        "group_title": band.group.title if band.group is not None else None,
        "invite_code": band.invite_code if invite_visible else None,
        "can_manage": await can_manage_band(session, viewer, band),
        "my_role": "лидер" if mine is not None and mine.is_owner else "участник" if mine is not None else "админ клуба",
        "leader_name": display_name(leader) if leader is not None else None,
        "weekly_limit_minutes": await booking_service.get_weekly_booking_limit_minutes(session),
        "week_used_minutes": await booking_service.get_band_booked_minutes_in_window(session, band.id, now),
        "members": members,
        "upcoming": [item for item in schedule if item["band_id"] == band.id],
        "concerts": [],  # numbers of the band in upcoming concerts: comes with the concerts' selection stage
    }


async def _bands_payload(session: AsyncSession, viewer: User, bands: list[Band]) -> list[dict]:
    visible = await band_service.invite_code_visible_ids(session, viewer.telegram_id, bands)
    schedule = [_mini_booking(item, viewer) for item in await booking_service.list_schedule(session, viewer)]
    own = await _own_rows(session, viewer)
    own_ids = {row["id"] for row in own}
    for item in schedule:
        item["is_mine"] = item["id"] in own_ids
    ordered = sorted(bands, key=lambda band: (not any(m.user_id == viewer.id and m.is_owner for m in band.members), band.id))
    return [await _band_payload(session, viewer, band, band.id in visible, schedule) for band in ordered]


def _mini_booking(item: dict, viewer: User | None) -> dict:
    """A booking row as the Mini App reads it (dates and times as strings, the person who booked as the contact)."""
    return {
        **_contacts(item, viewer is not None),
        "booking_date": item["booking_date"].isoformat(),
        "start_time": item["start_time"].isoformat(),
        "end_time": item["end_time"].isoformat(),
    }


@router.get("/bands")
async def bands(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """The viewer's bands with their members; the join code only for the people who run the band."""
    return {"bands": await _bands_payload(session, user, await band_service.list_user_bands(session, user.telegram_id))}


async def _one_band(session: AsyncSession, user: User, band_id: int) -> dict:
    await band_service.get_band_for_requester(session, band_id, user.telegram_id)  # visibility check
    # The session does not expire rows on commit: re-read the band so edits made a moment ago show up.
    fresh = await session.execute(
        select(Band)
        .where(Band.id == band_id)
        .options(*band_service.band_load_options())
        .execution_options(populate_existing=True)
    )
    return (await _bands_payload(session, user, [fresh.scalar_one()]))[0]


@router.post("/bands")
async def create_band(
    payload: WebAppBandCreate,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    band = await band_service.create_band(session, user.telegram_id, payload.name, payload.instrument_role)
    return await _one_band(session, user, band.id)


@router.post("/bands/join")
async def join_band(
    payload: WebAppBandJoin,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    band = await band_service.join_band(session, user.telegram_id, payload.invite_code, payload.instrument_role)
    return await _one_band(session, user, band.id)


@router.patch("/bands/{band_id}")
async def rename_band(
    band_id: int,
    payload: WebAppBandRename,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await band_service.update_band_name(session, band_id, user.telegram_id, payload.name)
    return await _one_band(session, user, band_id)


@router.patch("/bands/{band_id}/owner")
async def transfer_owner(
    band_id: int,
    payload: WebAppMemberPick,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await band_service.transfer_band_owner(session, band_id, user.telegram_id, payload.member_id)
    return await _one_band(session, user, band_id)


@router.patch("/bands/{band_id}/responsible")
async def set_responsible(
    band_id: int,
    payload: WebAppMemberPick,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await band_service.update_band_responsible(session, band_id, user.telegram_id, payload.member_id)
    return await _one_band(session, user, band_id)


@router.patch("/bands/{band_id}/members/{member_id}")
async def set_member_role(
    band_id: int,
    member_id: int,
    payload: WebAppMemberRole,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await band_service.update_member_role(session, band_id, member_id, user.telegram_id, payload.instrument_role)
    return await _one_band(session, user, band_id)


@router.delete("/bands/{band_id}/members/{member_id}")
async def remove_member(
    band_id: int,
    member_id: int,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await band_service.remove_band_member(session, band_id, member_id, user.telegram_id)


@router.delete("/bands/{band_id}")
async def delete_band(
    band_id: int,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await band_service.delete_band(session, band_id, user.telegram_id)


@router.get("/me")
async def me(
    identity: WebAppIdentity = Depends(webapp_identity),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Who is looking: profile, status, roles and language. Also answers for people who have not registered yet."""
    user = identity.user
    if user is None or not (user.first_name and user.last_name and user.study_group):
        # Not registered yet (or started in the bot and stopped before the name): the Mini App shows registration.
        return {
            "registered": False,
            "status": None,
            "language": _telegram_language(identity.telegram_user.get("language_code")),
            "telegram_id": int(identity.telegram_user["id"]),
            "first_name": identity.telegram_user.get("first_name"),
            "last_name": identity.telegram_user.get("last_name"),
            "telegram_username": identity.telegram_user.get("username"),
            "group": None,
            "is_admin": False,
            "roles": [],
            "permissions": {},
            "telegram_first_name": identity.telegram_user.get("first_name"),
            "reminder_offsets": ["evening", "120"],
        }
    group = await session.get(Group, user.group_id) if user.group_id else None
    return {
        "registered": True,
        "status": user.status,
        "language": user.language if user.language in LANGUAGES else settings.default_language,
        "telegram_id": user.telegram_id,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "study_group": user.study_group,
        "telegram_username": user.telegram_username,
        "profile_completed": user.profile_completed,
        "group": {"id": group.id, "slug": group.slug, "title": group.title} if group else None,
        "is_admin": await holds_admin_role(session, user),
        "roles": [
            {
                "name": item.role.name,
                "group": {"id": item.group.id, "slug": item.group.slug, "title": item.group.title} if item.group else None,
                **role_service.role_rights(item.role),
            }
            for item in await role_service.user_assignments(session, user)
        ],
        "permissions": await permission_summary(session, user),
        "notifications_enabled": user.notifications_enabled,
        "rehearsal_reminders_enabled": user.rehearsal_reminders_enabled,
        "band_notifications_enabled": user.band_notifications_enabled,
        "reminder_offsets": user_service.reminder_offsets(user),
        "applied_at": _local_iso(user.applied_at or user.created_at),
        "pending_band": {"kind": user.pending_band_action, "name": user.pending_band_name} if user.pending_band_action else None,
        "bot_username": await bot_identity.bot_username(),  # for band invite links
    }


def _local_iso(moment) -> str | None:
    """A naive UTC column as club-local time, to the minute."""
    if moment is None:
        return None
    from datetime import timezone
    from zoneinfo import ZoneInfo

    return moment.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None).isoformat(timespec="minutes")


@router.put("/me/notifications", response_model=WebAppNotificationSettings)
async def set_notifications(
    payload: WebAppNotificationSettings,
    user: User = Depends(fresh_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    updated = await user_service.update_profile(session, user.telegram_id, **payload.model_dump(exclude_none=True))
    return {
        "notifications_enabled": updated.notifications_enabled,
        "rehearsal_reminders_enabled": updated.rehearsal_reminders_enabled,
        "band_notifications_enabled": updated.band_notifications_enabled,
        "reminder_offsets": user_service.reminder_offsets(updated),
    }


@router.get("/locales/{language}")
async def locale(language: str) -> dict[str, str]:
    """Mini App strings from the bot's locale files (keys under `webapp.`); missing translations fall back to Russian."""
    if language not in LANGUAGES:
        raise NotFoundError("Unknown language")
    strings = {key: value for key, value in load_locale("ru").items() if key.startswith(LOCALE_NAMESPACE)}
    strings.update({key: value for key, value in load_locale(language).items() if key.startswith(LOCALE_NAMESPACE)})
    return strings
