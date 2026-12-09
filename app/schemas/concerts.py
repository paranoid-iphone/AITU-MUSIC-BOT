from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, model_validator

Instrument = Literal["vocals", "guitar", "bass", "drums", "keys"]


class ConcertCreate(BaseModel):
    title: str = Field(min_length=1, max_length=150, pattern=r"\S")
    event_date: date
    start_time: time | None = None
    location: str | None = Field(default=None, max_length=150)
    submission_deadline: date | None = None
    dress: "Dress | None" = None
    limits: dict[Instrument, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_dates_and_limits(self):
        if self.submission_deadline and self.submission_deadline > self.event_date:
            raise ValueError("Submission deadline must precede the concert")
        if self.start_time and self.start_time.tzinfo is not None:
            raise ValueError("Use club local time")
        if any(limit < 0 or limit > 99 for limit in self.limits.values()):
            raise ValueError("Invalid instrument limit")
        return self


class Video(BaseModel):
    video_url: HttpUrl


class ConcertApplication(Video):
    band_id: int
    song_title: str = Field(min_length=1, max_length=150, pattern=r"\S")
    members: dict[int, Instrument] = Field(min_length=1, max_length=100)


class Decision(BaseModel):
    application_id: int
    status: Literal["accepted", "revise", "rejected"]
    comment: str = Field(default="", max_length=500)


class ConcertOrder(BaseModel):
    application_ids: list[int] = Field(max_length=1000)


class Dress(BaseModel):
    start: datetime
    end: datetime

    @model_validator(mode="after")
    def check_slot(self):
        if self.start.tzinfo or self.end.tzinfo or self.start >= self.end or self.start.date() != self.end.date():
            raise ValueError("Use a single-day time range in club local time")
        return self


ConcertCreate.model_rebuild()
