"""Club concerts in the Mini App (`services/concerts.py`): the list, a concert's card, numbers, the admin's steps of
the selection, the dress rehearsal, the performance history and its photos."""
from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.webapp_auth import current_webapp_user, fresh_webapp_user, optional_webapp_user
from app.db.models import User
from app.db.session import get_session
from app.schemas.concerts import (
    ConcertCreate,
    DecisionBody,
    DressBody,
    HistoryPhotosBody,
    HistoryRecordBody,
    NumberBody,
    OrderBody,
    ResubmitBody,
    StageBody,
)
from app.services import concerts as concert_service
from app.services.errors import ConflictError

router = APIRouter(prefix="/webapp/api", tags=["webapp"])
photos_router = APIRouter(prefix="/webapp", tags=["webapp"])


@router.get("/concerts")
async def concerts(user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return await concert_service.overview(session, user)


# declared before /concerts/{concert_id}: the path would match it too
@router.get("/concerts/today-dress")
async def today_dress(viewer: User | None = Depends(optional_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Today's dress rehearsals with the running order, for the banner over the schedule."""
    return {"items": await concert_service.today_dress(session, viewer)}


@router.get("/concerts/{concert_id}")
async def concert(concert_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return await concert_service.detail(session, user, concert_id)


@router.post("/concerts")
async def create_concert(payload: ConcertCreate, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    event = await concert_service.create_concert(
        session, user, payload.title, payload.day, payload.start, payload.location, payload.deadline,
        payload.dress, payload.dress_from, payload.dress_to, payload.limits,
    )
    return {"id": event.id}


@router.post("/concerts/{concert_id}/applications")
async def submit_number(concert_id: int, payload: NumberBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    number = await concert_service.submit_number(
        session, user, concert_id, payload.band_id, payload.title, payload.video, payload.member_ids, payload.role
    )
    return {"id": number.id}


@router.post("/concerts/{concert_id}/resubmit")
async def resubmit(concert_id: int, payload: ResubmitBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await concert_service.resubmit(session, user, concert_id, payload.id, payload.video)
    return {"ok": True}


@router.post("/concerts/{concert_id}/stage")
async def stage(concert_id: int, payload: StageBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    if payload.stage != "review":
        raise ConflictError("Not possible at this stage of the concert")
    await concert_service.start_review(session, user, concert_id)
    return {"ok": True}


@router.post("/concerts/{concert_id}/decision")
async def decision(concert_id: int, payload: DecisionBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await concert_service.decide(session, user, concert_id, payload.id, payload.status, payload.comment)
    return {"ok": True}


@router.post("/concerts/{concert_id}/publish")
async def publish(concert_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return {"told": await concert_service.publish(session, user, concert_id)}


@router.post("/concerts/{concert_id}/order")
async def order(concert_id: int, payload: OrderBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await concert_service.set_order(session, user, concert_id, payload.ids)
    return {"ok": True}


@router.post("/concerts/{concert_id}/order-publish")
async def order_publish(concert_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return {"told": await concert_service.publish_order(session, user, concert_id)}


@router.post("/concerts/{concert_id}/dress")
async def dress(concert_id: int, payload: DressBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return {"told": await concert_service.set_dress(session, user, concert_id, payload.dress, payload.from_, payload.to)}


@router.post("/concerts/{concert_id}/ask-names")
async def ask_names(concert_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    """The bot asks the people of the concert who have no first and last name to fill them in."""
    return {"told": await concert_service.ask_for_full_names(session, user, concert_id)}


@router.post("/history")
async def add_history(payload: HistoryRecordBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    await concert_service.add_record(session, user, payload.title, payload.day, payload.location, payload.role, payload.photos)
    return {"ok": True}


@router.post("/history/photos")
async def add_history_photos(payload: HistoryPhotosBody, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    return {"added": await concert_service.add_photos(session, user, payload.key, payload.photos)}


@photos_router.get("/photos/{token}")
async def history_photo(token: str, session: AsyncSession = Depends(get_session)) -> Response:
    """A photo from someone's performance history. The random token is the only key: an <img> sends no signed header."""
    item = await concert_service.photo(session, token)
    return Response(item.data, media_type=item.content_type, headers={"Cache-Control": "private, max-age=31536000, immutable"})
