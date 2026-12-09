"""Bodies of the Mini App's concert routes (`api/routes/webapp_concerts.py`)."""
import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

PHOTO_DATA_URL_MAX = 4_500_000  # base64 of a 3 MB photo plus the prefix


class ConcertCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    title: str = Field(min_length=1, max_length=150)
    day: dt.date = Field(alias="date")
    start: dt.time = Field(alias="time")
    location: str | None = Field(default=None, max_length=150)
    deadline: dt.date
    dress: dt.date | None = None
    dress_from: dt.time | None = None
    dress_to: dt.time | None = None
    limits: dict[str, int] | None = None


class NumberBody(BaseModel):
    band_id: int | None = None
    title: str = Field(min_length=1, max_length=150)
    video: str = Field(min_length=1, max_length=500)
    member_ids: list[int] = Field(default_factory=list, max_length=30)
    role: str | None = Field(default=None, max_length=80)  # what a solo performer does, «вокал» when empty


class ResubmitBody(BaseModel):
    id: int
    video: str = Field(min_length=1, max_length=500)


class StageBody(BaseModel):
    stage: str


class DecisionBody(BaseModel):
    id: int
    status: Literal["passed", "rework", "rejected"]
    comment: str | None = Field(default=None, max_length=300)


class OrderBody(BaseModel):
    ids: list[int] = Field(max_length=200)


class DressBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    dress: dt.date
    from_: dt.time = Field(alias="from")
    to: dt.time


class HistoryRecordBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    title: str = Field(min_length=1, max_length=150)
    day: dt.date = Field(alias="date")
    location: str | None = Field(default=None, max_length=150)
    role: str | None = Field(default=None, max_length=100)
    photos: list[str] = Field(default_factory=list, max_length=12)


class HistoryPhotosBody(BaseModel):
    key: str = Field(max_length=40)
    photos: list[str] = Field(min_length=1, max_length=12)
