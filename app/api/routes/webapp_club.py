"""Mini App routes added with the approved club mockup: registration in the app, notices, profile, people's cards,
the club's other bands, song suggestions and the owner choice when editing a booking."""
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.routes.webapp import _bands_payload
from app.api.routes.webapp_admin import person as admin_person
from app.api.routes.webapp_admin import person_bands
from app.api.webapp_auth import WebAppIdentity, current_webapp_user, fresh_webapp_identity, webapp_identity
from app.db.models import Band, BandMember, Booking, BookingStatus, User, UserStatus
from app.db.session import get_session
from app.schemas.users import WebAppLanguage, WebAppProfileUpdate, WebAppRegistration
from app.services import bookings as booking_service
from app.services import concerts as concert_service
from app.services import notices as notice_service
from app.services import users as user_service
from app.services.errors import NotFoundError
from app.services.permissions import has_permission, permitted_group_ids
from app.services.schedule_history import display_name

router = APIRouter(prefix="/webapp/api", tags=["webapp"])
# who may change their own name, group and language: members and those whose application waits
EDITABLE_STATUSES = (UserStatus.APPROVED.value, UserStatus.PENDING.value)

RECENT_SONGS = 5


@router.get("/notices")
async def notices(identity: WebAppIdentity = Depends(webapp_identity), session: AsyncSession = Depends(get_session)) -> dict:
    """Bot messages about the viewer's own rehearsals and requests, shown above the schedule until dismissed.
    Open to anyone who opens the app: the schedule asks for them before the application is approved too."""
    if identity.user is None:
        return {"notices": []}
    return {"notices": await notice_service.list_active(session, identity.user)}


@router.delete("/notices/{notice_id}")
async def dismiss_notice(notice_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await notice_service.dismiss(session, user, notice_id)
    return {"ok": True}


@router.put("/me/language")
async def set_language(
    payload: WebAppLanguage, identity: WebAppIdentity = Depends(fresh_webapp_identity), session: AsyncSession = Depends(get_session)
) -> dict:
    """The app's and the bot's language. A newcomer without a record keeps the choice in the browser until registering."""
    if identity.user is None or identity.user.status not in EDITABLE_STATUSES:
        return {"language": payload.language}
    updated = await user_service.update_profile(session, identity.user.telegram_id, language=payload.language)
    return {"language": updated.language}


@router.put("/me")
async def update_me(payload: WebAppProfileUpdate, identity: WebAppIdentity = Depends(fresh_webapp_identity), session: AsyncSession = Depends(get_session)) -> dict:
    """Name and study group, from the profile (a member) or the waiting card (a newcomer whose request is pending)."""
    user = identity.user
    if user is None or user.status not in EDITABLE_STATUSES:
        raise NotFoundError("User not found")
    updated = await user_service.update_profile(
        session, user.telegram_id, first_name=_cap(payload.first_name), last_name=_cap(payload.last_name), study_group=payload.study_group.strip().upper()
    )
    return {"first_name": updated.first_name, "last_name": updated.last_name, "study_group": updated.study_group}


def _cap(value: str) -> str:
    value = value.strip()
    return value[:1].upper() + value[1:]


@router.post("/register")
async def register(payload: WebAppRegistration, identity: WebAppIdentity = Depends(fresh_webapp_identity), session: AsyncSession = Depends(get_session)) -> dict:
    user, band = await user_service.register_from_app(
        session,
        identity.telegram_user,
        _cap(payload.first_name),
        _cap(payload.last_name),
        payload.study_group.strip().upper(),
        payload.instrument_role,
        payload.band_code,
        payload.band_name,
        payload.language,
    )
    return {"status": user.status, "joined": band}


@router.get("/invites/{code}")
async def invite(code: str, identity: WebAppIdentity = Depends(webapp_identity), session: AsyncSession = Depends(get_session)) -> dict:
    """What a newcomer who opened a band's invite link sees before registering: the band, its leader and members."""
    band = await session.scalar(
        select(Band)
        .where(Band.invite_code == code.strip().upper())
        .options(selectinload(Band.members).selectinload(BandMember.user))
        .execution_options(populate_existing=True)  # members who joined since the session last saw the band count too
    )
    if band is None:
        raise NotFoundError("Invite code not found")
    members = sorted(band.members, key=lambda item: (not item.is_owner, item.id))
    leader = next((item.user for item in members if item.is_owner), None)
    names = [item.user.first_name or display_name(item.user) for item in members]
    more = len(names) - 3
    listed = ", ".join(names[:3]) + (f" и ещё {more}" if more > 0 else "")
    return {
        "code": band.invite_code,
        "band": band.name,
        "from": display_name(leader) if leader is not None else None,
        "members": f"{_members_word(len(names))}: {listed}",
    }


def _members_word(n: int) -> str:
    mod10, mod100 = n % 10, n % 100
    word = "участник" if mod10 == 1 and mod100 != 11 else "участника" if 2 <= mod10 <= 4 and not 12 <= mod100 <= 14 else "участников"
    return f"{n} {word}"


@router.get("/recent-songs")
async def recent_songs(
    band_id: int | None = None,
    personal: int = 0,
    user: User = Depends(current_webapp_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Titles to offer under «Что репетируете»: the band's numbers in upcoming concerts (marked `concert`), then what
    the band (or the viewer alone) rehearsed lately, newest first."""
    stmt = select(Booking.song_title).where(Booking.status == BookingStatus.CONFIRMED.value, Booking.song_title.is_not(None), Booking.song_title != "")
    numbers: list[dict] = []
    if band_id is not None and not personal:
        member = await session.scalar(select(BandMember).where(BandMember.band_id == band_id, BandMember.user_id == user.id))
        if member is None:
            return {"songs": []}
        stmt = stmt.where(Booking.band_id == band_id)
        numbers = [{"title": item["number"], "concert": True} for item in await concert_service.band_numbers(session, band_id) if item["number"]]
    else:
        stmt = stmt.where(Booking.band_id.is_(None), Booking.purpose == "personal", Booking.created_by_id == user.id)
    titles = await session.scalars(stmt.order_by(Booking.booking_date.desc(), Booking.start_time.desc()).limit(50))
    taken = {item["title"] for item in numbers}
    songs = [title for title in dict.fromkeys(titles) if title not in taken][:RECENT_SONGS]
    return {"songs": list({item["title"]: item for item in numbers}.values()) + [{"title": title} for title in songs]}


@router.get("/people/{telegram_id}")
async def person_card(telegram_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Anyone's card by name or @tag. Members see the name, @tag, study group and bands; moderators the whole record."""
    target = await session.scalar(select(User).where(User.telegram_id == telegram_id))
    if target is None or target.status == UserStatus.DELETED.value:
        raise NotFoundError("User not found")
    if await has_permission(session, user, "users.moderate", target.group_id):
        return await admin_person(session, target)
    if target.status != UserStatus.APPROVED.value:
        raise NotFoundError("User not found")
    return {
        "telegram_id": target.telegram_id,
        "first_name": target.first_name,
        "last_name": target.last_name,
        "telegram_username": target.telegram_username,
        "study_group": target.study_group,
        "bands": await person_bands(session, target),
    }


@router.get("/bands/club")
async def club_bands(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Bands the viewer manages as staff (`bands.manage`) but does not play in; empty for everyone else."""
    group_ids = await permitted_group_ids(session, user, "bands.manage")
    if group_ids is not None and not group_ids:
        return {"bands": []}
    from app.services.bands import band_load_options

    stmt = select(Band).options(*band_load_options()).where(~Band.members.any(BandMember.user_id == user.id)).order_by(Band.id)
    if group_ids is not None:
        stmt = stmt.where(Band.group_id.in_(group_ids))
    bands = list((await session.scalars(stmt)).unique())
    return {"bands": await _bands_payload(session, user, bands)}


@router.get("/bookings/{booking_id}/owner-options")
async def owner_options(booking_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Whom an edited booking may be moved to: the editor's bands (staff: the bands of the booking's group) and a
    personal rehearsal, each with the band's weekly limit and what is used without this booking."""
    return {"options": await booking_service.owner_options(session, user, booking_id)}

