from datetime import datetime

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import Response
from PIL import Image, ImageOps, UnidentifiedImageError
from io import BytesIO
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.webapp_auth import current_webapp_user, fresh_webapp_user
from app.bot.i18n import t
from app.core.timezone import now_local
from app.db.models import BandMember, Event, EventApplication, EventApplicationMember, HistoryPhoto, PersonalEventHistory, User
from app.db.session import get_session
from app.schemas.concerts import ConcertApplication, ConcertCreate, ConcertOrder, Decision, Dress, Video
from app.schemas.events import PersonalEventHistoryCreate, PersonalEventHistoryUpdate
from app.services import concerts, events, outbox
from app.services.errors import ConflictError, ForbiddenError, NotFoundError
from app.services.permissions import require_permission

router = APIRouter()


async def concert_staff(user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> User:
    await require_permission(session, user, "events.manage")
    return user


@router.get("/concerts")
async def list_concerts(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    today = now_local().date()
    return {"concerts": [concerts.summary(event) for event in await events.list_events(session) if event.event_date >= today]}


@router.get("/admin/concerts/past")
async def past_concerts(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await require_permission(session, user, "events.manage")
    today = now_local().date()
    return {"concerts": [concerts.summary(event) for event in await events.list_events(session) if event.event_date < today]}


@router.post("/concerts")
async def create_concert(payload: ConcertCreate, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    if payload.dress:
        concerts.validate_dress(Event(event_date=payload.event_date, concert_start=payload.start_time), payload.dress.start, payload.dress.end)
    event = await events.create_event(
        session, user.telegram_id, title=payload.title.strip(), event_date=payload.event_date,
        location=payload.location, submission_deadline=payload.submission_deadline, concert_stage="submission",
        concert_start=payload.start_time, concert_limits={key: value for key, value in payload.limits.items() if value},
        dress_start=payload.dress.start if payload.dress else None, dress_end=payload.dress.end if payload.dress else None,
    )
    return concerts.summary(event)


@router.get("/concerts/{concert_id}")
async def concert_detail(concert_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return await concerts.detail(session, await concerts.load(session, concert_id), user)


@router.get("/concerts/{concert_id}/usage/{band_id}")
async def usage(concert_id: int, band_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    members = list((await session.scalars(select(BandMember).where(BandMember.band_id == band_id))).all())
    if not any(member.is_owner and member.user_id == user.id for member in members):
        raise ForbiddenError("Only the band leader may submit a number")
    counts = concerts.instrument_counts(await concerts.load(session, concert_id))
    return {"usage": {
        member.id: {instrument: count for (user_id, instrument), count in counts.items() if user_id == member.user_id}
        for member in members
    }}


@router.post("/concerts/{concert_id}/applications")
async def submit(concert_id: int, payload: ConcertApplication, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    concerts.require_stage(event, "submission")
    if now_local().date() > (event.submission_deadline or event.event_date):
        raise ConflictError("The submission deadline has passed")
    members = list((await session.scalars(select(BandMember).where(BandMember.band_id == payload.band_id))).all())
    if not any(member.is_owner and member.user_id == user.id for member in members):
        raise ForbiddenError("Only the band leader may submit a number")
    selected = {member.id: member.user_id for member in members if member.id in payload.members}
    if selected.keys() != payload.members.keys():
        raise ConflictError("Choose members from the selected band")
    participants = list((await session.scalars(select(User).where(User.id.in_(selected.values()), User.status == "approved"))).all())
    if len(participants) != len(selected):
        raise ConflictError("All performers must be approved members")
    counts = concerts.instrument_counts(event)
    for member_id, instrument in payload.members.items():
        limit = (event.concert_limits or {}).get(instrument, 0)
        if limit and counts[selected[member_id], instrument] >= limit:
            raise ConflictError("A performer has reached the instrument limit")
    number = EventApplication(
        event_id=event.id, band_id=payload.band_id, submitted_by_id=user.id,
        song_title=payload.song_title.strip(), video_url=str(payload.video_url),
        members=[
            EventApplicationMember(user_id=selected[member_id], instrument_role=instrument)
            for member_id, instrument in payload.members.items()
        ],
    )
    session.add(number)
    await session.flush()
    await concerts.finish(session, user, event, "application.submit")
    return {"id": number.id}


@router.post("/concerts/{concert_id}/applications/{application_id}/resubmit")
async def resubmit(concert_id: int, application_id: int, payload: Video, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    concerts.require_stage(event, "selection")
    item = concerts.numbered_item(event, application_id)
    await events._require_application_manager(session, user.telegram_id, item)
    if item.decision != "revise":
        raise ConflictError("This number is not awaiting a revision")
    item.video_url = str(payload.video_url)
    item.decision = item.decision_comment = None
    await concerts.finish(session, user, event, "application.resubmit")
    return {"ok": True}


@router.post("/concerts/{concert_id}/stage")
async def selection(concert_id: int, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    concerts.require_stage(event, "submission")
    event.concert_stage = "selection"
    event.status = "closed"
    await concerts.finish(session, user, event, "selection")
    return concerts.summary(event)


@router.post("/concerts/{concert_id}/decision")
async def decide(concert_id: int, payload: Decision, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    concerts.require_stage(event, "selection")
    item = concerts.numbered_item(event, payload.application_id)
    item.decision = payload.status
    item.decision_comment = payload.comment.strip()
    if payload.status == "revise":
        concerts.notify(session, event, [item], "concert.notice.revise")
    await concerts.finish(session, user, event, "decision")
    return concerts.application(event, item, True)


@router.post("/concerts/{concert_id}/publish")
async def publish(concert_id: int, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    concerts.require_stage(event, "selection")
    if any(item.decision not in {"accepted", "rejected"} for item in event.applications):
        raise ConflictError("Resolve all applications before publishing")
    event.concert_stage = "published"
    event.draft_order = [item.id for item in sorted(concerts.accepted(event), key=lambda item: item.id)]
    for status in ("accepted", "rejected"):
        concerts.notify(session, event, [item for item in event.applications if item.decision == status], f"concert.notice.{status}")
    await concerts.finish(session, user, event, "publish")
    return concerts.summary(event)


@router.put("/concerts/{concert_id}/order")
async def save_order(concert_id: int, payload: ConcertOrder, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    concerts.require_stage(event, "published")
    concerts.set_order(event, payload.application_ids)
    await concerts.finish(session, user, event, "order")
    return {"ok": True}


@router.post("/concerts/{concert_id}/order-publish")
async def publish_order(concert_id: int, payload: ConcertOrder | None = None, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    concerts.require_stage(event, "published")
    if payload is not None:
        concerts.set_order(event, payload.application_ids)
    if event.draft_order != event.published_order:
        event.published_order = event.draft_order
        concerts.notify(session, event, concerts.accepted(event), "concert.notice.order")
        await concerts.finish(session, user, event, "order.publish")
    elif payload is not None:
        await session.commit()
    return {"order": concerts.ordered(event)}


@router.put("/concerts/{concert_id}/dress")
async def dress(concert_id: int, payload: Dress, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    if event.concert_stage is None:
        raise ConflictError("Dress rehearsal requires a Mini App concert")
    concerts.validate_dress(event, payload.start, payload.end)
    if (event.dress_start, event.dress_end) != (payload.start, payload.end):
        event.dress_start, event.dress_end = payload.start, payload.end
        if event.concert_stage == "published":
            concerts.notify(session, event, concerts.accepted(event), "concert.notice.dress")
        await concerts.finish(session, user, event, "dress")
    return concerts.summary(event)


@router.get("/design/today-dress")
@router.get("/design/dress-day")
async def today_dress(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    today = now_local().date()
    ids = (await session.scalars(select(Event.id).where(Event.dress_start >= datetime.combine(today, datetime.min.time()),
                                                      Event.dress_start <= datetime.combine(today, datetime.max.time())))).all()
    rows = []
    for concert_id in ids:
        event = await concerts.load(session, concert_id)
        mine = [item.id for item in concerts.accepted(event) if concerts.is_mine(item, user)]
        rows.append({**concerts.summary(event), "order": concerts.ordered(event), "my_applications": mine})
    return {"concerts": rows}


@router.get("/concerts/{concert_id}/dsvr")
async def roster(concert_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await require_permission(session, user, "events.manage")
    return {"people": concerts.roster(await concerts.load(session, concert_id))}


@router.get("/concerts/{concert_id}/dsvr.xlsx")
async def roster_export(concert_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> Response:
    await require_permission(session, user, "events.manage")
    data = concerts.roster_workbook(await concerts.load(session, concert_id), user.language)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="dsvr.xlsx"'})


@router.post("/concerts/{concert_id}/dsvr/{telegram_id}/request-name")
async def request_name(concert_id: int, telegram_id: int, user: User = Depends(concert_staff), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concerts.load(session, concert_id, lock=True)
    if not any(row["telegram_id"] == telegram_id and row["incomplete"] for row in concerts.roster(event)):
        raise NotFoundError("Participant needing a name was not found")
    participant = await session.scalar(select(User).where(User.telegram_id == telegram_id, User.status == "approved"))
    if participant is None:
        raise NotFoundError("Participant not found")
    if participant.notifications_enabled:
        outbox.queue_notification(session, telegram_id, t(participant.language, "concert.notice.name"), screen="me", language=participant.language)
        await concerts.finish(session, user, event, "request_name")
    return {"sent": participant.notifications_enabled}


class PersonalNote(PersonalEventHistoryCreate):
    telegram_id: int = 0


class PersonalNoteEdit(PersonalEventHistoryUpdate):
    telegram_id: int = 0


@router.get("/history")
async def history(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    today = now_local().date().isoformat()
    result = await events.list_user_event_history(session, user.telegram_id)
    rows = [row for row in result if row["source"] == "personal" or (
        row["event_date"] < today and (row["concert_stage"] is None or row["decision"] == "accepted")
    )]
    personal_ids = [row["id"] for row in rows if row["source"] == "personal"]
    photos = {}
    if personal_ids:
        for photo_id, history_id in await session.execute(select(HistoryPhoto.id, HistoryPhoto.history_id).where(HistoryPhoto.history_id.in_(personal_ids))):
            photos.setdefault(history_id, []).append(photo_id)
    for row in rows:
        if row["source"] == "personal":
            row["photos"] = photos.get(row["id"], [])
    return {"items": rows}


@router.post("/history")
async def create_note(payload: PersonalNote, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    item = await events.create_personal_event_history(session, user.telegram_id, journal=False, **payload.model_dump(exclude={"telegram_id"}))
    return {"id": item.id}


@router.patch("/history/{item_id}")
async def update_note(item_id: int, payload: PersonalNoteEdit, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    item = await events.update_personal_event_history(session, user.telegram_id, item_id, journal=False, **payload.model_dump(exclude={"telegram_id"}, exclude_unset=True, exclude_none=True))
    return {"id": item.id}


@router.delete("/history/{item_id}")
async def delete_note(item_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return await events.delete_personal_event_history(session, user.telegram_id, item_id, journal=False)


@router.post("/history/photos/{item_id}")
async def upload_photo(item_id: int, file: UploadFile = File(), user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    owned = await session.scalar(select(PersonalEventHistory).where(
        PersonalEventHistory.id == item_id, PersonalEventHistory.user_id == user.id).with_for_update())
    if owned is None:
        raise NotFoundError("Personal event not found")
    ids = (await session.scalars(select(HistoryPhoto.id).where(HistoryPhoto.history_id == item_id).limit(6))).all()
    if len(ids) >= 6:
        raise ConflictError("An event may have up to six photos")
    maximum = 5 * 1024 * 1024
    data = await file.read(maximum + 1)
    if len(data) > maximum:
        raise ConflictError("Photo exceeds 5 MB")
    try:
        output = BytesIO()
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 16_000_000:
                raise ConflictError("Photo dimensions are too large")
            corrected = ImageOps.exif_transpose(image)
            corrected.thumbnail((2048, 2048))
            corrected.convert("RGB").save(output, format="JPEG", quality=87)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ConflictError("Upload a JPEG, PNG or WebP image") from error
    photo = HistoryPhoto(history_id=item_id, content=output.getvalue())
    session.add(photo)
    await session.commit()
    return {"id": photo.id}


async def owned_photo(session: AsyncSession, photo_id: int, user: User) -> HistoryPhoto:
    photo = await session.scalar(select(HistoryPhoto).join(PersonalEventHistory).where(
        HistoryPhoto.id == photo_id, PersonalEventHistory.user_id == user.id))
    if photo is None:
        raise NotFoundError("Photo not found")
    return photo


@router.get("/history/photos/{photo_id}")
async def read_photo(photo_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> Response:
    photo = await owned_photo(session, photo_id, user)
    return Response(photo.content, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.delete("/history/photos/{photo_id}")
async def delete_photo(photo_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await session.delete(await owned_photo(session, photo_id, user))
    await session.commit()
    return {"ok": True}
