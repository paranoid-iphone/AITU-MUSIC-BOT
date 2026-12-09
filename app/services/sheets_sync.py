"""One-way backup of the schedule to Google Sheets (bot -> sheet).

If the server goes down, the sheet still holds the current and next week's schedule plus the full change history.

- Sheet "Расписание": rewritten whenever the schedule changes (this week up to 30 days ahead, confirmed bookings).
  The ID columns (booking, band, author) let `app.tools.restore_from_sheets` put the bookings back.
- Sheet "История": every schedule change is added exactly once (marked with `sheets_synced_at`), newest on top.
- Sheet "Концерты": the concerts of the last EVENTS_PAST_DAYS days and later with the members of every band application,
  one row per member (a concert without applications gets one row), rewritten whenever it changed.
- Sheet "Сетка": this week and the next as a timetable. Its formulas read "Расписание" and find the week from today's date,
  so it keeps working with the bot down; the bot only writes it once per process and when the room hours change.
  Its second row says "Обновлено ботом: ДД.ММ ЧЧ:ММ" (club time), rewritten every STATUS_SECONDS and after each rebuild,
  so a stale time means the bot is down.

Writes are debounced (DEBOUNCE_SECONDS: a burst of changes becomes one write). History goes out in batches of
HISTORY_BATCH rows, oldest first, so a long backlog takes several rounds. If Google is unreachable the worker waits
RETRY_SECONDS and tries again; unsynced rows stay unsynced. Besides the wake-up from `request_sync` it also runs every
POLL_SECONDS as a safety net.
Without GOOGLE_SHEETS_ID / GOOGLE_SERVICE_ACCOUNT_FILE the whole feature is off.
"""
import asyncio
import hashlib
import json
import logging
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.timezone import now_local, utcnow
from app.db.models import Booking, BookingStatus, Event, EventApplication, EventApplicationMember, ScheduleChange
from app.services.bookings import (
    PERSONAL_LABEL_PREFIX,
    STAFF_LABEL,
    _band_info,
    _booking_load_options,
    booking_owner_label,
    effective_booking_window,
    get_booking_window_minutes,
    list_date_hours,
)
from app.services.schedule_history import ACTION_TITLES, describe_slot, person_name
from app.services.weeks import week_start_of

logger = logging.getLogger(__name__)

SCHEDULE_SHEET = "Расписание"
HISTORY_SHEET = "История"
EVENTS_SHEET = "Концерты"
SCHEDULE_HEADER = [
    "Дата", "День", "Начало", "Конец", "Номер", "Направление", "Ответственный", "Telegram ответственного",
    "Цель", "Песня / название", "Источник", "ID брони", "ID номера", "ID автора",
]
HISTORY_HEADER = ["Время", "Кто", "Действие", "Номер", "Было", "Стало", "Причина", "ID брони", "ID записи"]
# Pixel widths of the visible "Расписание" columns, in SCHEDULE_HEADER order; the ID columns after them are hidden.
SCHEDULE_COLUMN_WIDTHS = [95, 45, 65, 65, 320, 110, 180, 185, 100, 180, 120]
HEADER_BACKGROUND = {"red": 0.20, "green": 0.26, "blue": 0.36}
WHITE = {"red": 1.0, "green": 1.0, "blue": 1.0}
DAY_STRIPE = {"red": 0.91, "green": 0.95, "blue": 1.0}
# Pixel widths of the visible "История" columns, in HISTORY_HEADER order; the ID columns after them are hidden.
HISTORY_COLUMN_WIDTHS = [150, 180, 210, 320, 170, 170, 240]
# History row colours: the actions of ScheduleChange that share one.
HISTORY_ACTION_COLOURS = [
    (("created",), {"red": 0.85, "green": 0.94, "blue": 0.83}),
    (("updated",), {"red": 1.0, "green": 0.95, "blue": 0.76}),
    (("cancelled", "preempted"), {"red": 0.98, "green": 0.84, "blue": 0.82}),
    (("auto_assigned", "restored"), {"red": 0.82, "green": 0.91, "blue": 0.98}),
]
EVENTS_HEADER = [
    "Концерт", "Дата", "Место", "Номер", "Песня", "Фамилия", "Имя", "Учебная группа", "Роль", "Telegram", "ID концерта", "ID заявки",
]
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
PURPOSES = {"concert": "к концерту", "self": "для себя", "personal": "личная", "staff": "стафф / ДСВР"}
SOURCES = {"manual": "вручную", "auto": "авто-распределение", "dsvr": "ДСВР", "staff": "админ"}
GRID_SHEET = "Сетка"
GRID_WARNING = (
    "Сетка строится из листа «Расписание». Правки в таблице пока не попадают в бота и будут перезаписаны. "
    "Важное на время сбоя записывайте отдельно и передавайте админу."
)
GRID_WEEKS = 2
GRID_DAYS = 7
SLOT_MINUTES = 30
GRID_SOURCE_LAST_ROW = 1000  # the list is sorted by date, so two weeks always sit well above this row
GRID_TIME_HEADER = "Время"
GRID_STATUS_CELL = "B2"  # under the warning, over the first week: the reserved second row
STATUS_PREFIX = "Обновлено ботом: "
STATUS_SECONDS = 300  # the status line is refreshed this often, bookings or not
GRID_TIME_WIDTH = 60
GRID_DAY_WIDTH = 175
GRID_WARNING_COLOUR = {"red": 1.0, "green": 0.95, "blue": 0.76}
GRID_BAND_COLOUR = {"red": 0.76, "green": 0.87, "blue": 0.97}
GRID_PERSONAL_COLOUR = {"red": 0.80, "green": 0.92, "blue": 0.78}
GRID_STAFF_COLOUR = {"red": 0.99, "green": 0.85, "blue": 0.70}
SCHEDULE_HORIZON_DAYS = 30
EVENTS_PAST_DAYS = 60
HISTORY_BATCH = 500
DEBOUNCE_SECONDS = 5
RETRY_SECONDS = 30
POLL_SECONDS = 60
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


class SheetsBackend(Protocol):
    def replace_schedule(self, rows: list[list]) -> None: ...

    def append_history(self, rows: list[list]) -> None: ...

    def replace_events(self, rows: list[list]) -> None: ...

    def replace_grid(self, rows: list[list[str]]) -> None: ...

    def update_status(self, text: str) -> None: ...


def is_enabled() -> bool:
    return bool(settings.google_sheets_id and settings.google_service_account_file)


def build_schedule_rows(bookings: list[Booking]) -> list[list]:
    rows: list[list] = [SCHEDULE_HEADER]
    for booking in sorted(bookings, key=lambda item: (item.booking_date, item.start_time, item.id)):
        info = _band_info(booking)
        username = booking.band.responsible.telegram_username if booking.band is not None and booking.band.responsible else None
        rows.append(
            [
                booking.booking_date.isoformat(),
                WEEKDAYS[booking.booking_date.weekday()],
                booking.start_time.strftime("%H:%M"),
                booking.end_time.strftime("%H:%M"),
                booking_owner_label(booking),
                info["group_title"] or "",
                info["responsible_name"] or "",
                f"@{username}" if username else "",
                PURPOSES.get(booking.purpose, booking.purpose),
                booking.song_title or "",
                SOURCES.get(booking.source, booking.source),
                booking.id,
                booking.band_id or "",
                booking.created_by_id,
            ]
        )
    return rows


def build_event_rows(events: list[Event]) -> list[list]:
    rows: list[list] = [EVENTS_HEADER]
    for event in sorted(events, key=lambda item: (item.event_date, item.id)):
        head = [event.title, event.event_date.isoformat(), event.location or ""]
        applications = sorted(event.applications, key=lambda item: item.id)
        if not applications:
            rows.append([*head, "", "", "", "", "", "", "", event.id, ""])
        for application in applications:
            for member in sorted(application.members, key=lambda item: item.id):
                user = member.user
                rows.append(
                    [
                        *head,
                        application.band.name,
                        application.song_title or "",
                        user.last_name or "",
                        user.first_name or "",
                        user.study_group or "",
                        member.instrument_role or "",
                        f"@{user.telegram_username}" if user.telegram_username else "",
                        event.id,
                        application.id,
                    ]
                )
    return rows


def build_history_rows(changes: list[ScheduleChange]) -> list[list]:
    zone = ZoneInfo(settings.timezone)
    rows = []
    for change in changes:
        stamp = change.created_at.replace(tzinfo=timezone.utc).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
        rows.append(
            [
                stamp,
                person_name(change.actor),
                ACTION_TITLES.get(change.action, change.action),
                change.band_name or "",
                describe_slot(change.before) if change.before else "",
                describe_slot(change.after) if change.after else "",
                change.reason or "",
                change.booking_id or "",
                change.id,
            ]
        )
    return rows


def _table_layout_requests(sheet_id: int, existing_rules: int, column_widths: list[int], total_columns: int) -> list[dict]:
    """The look both data sheets share: a frozen, coloured header, column widths, and hidden columns after the visible ones.

    `existing_rules` conditional format rules of the sheet are removed first, so a restart does not stack copies.
    """
    width_requests = [
        {
            "updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": index, "endIndex": index + 1},
                "properties": {"pixelSize": width},
                "fields": "pixelSize",
            }
        }
        for index, width in enumerate(column_widths)
    ]
    return [
        *[{"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": 0}} for _ in range(existing_rules)],
        {
            "updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
                "fields": "gridProperties.frozenRowCount",
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                "cell": {"userEnteredFormat": {"backgroundColor": HEADER_BACKGROUND, "textFormat": {"bold": True, "foregroundColor": WHITE}}},
                "fields": "userEnteredFormat(backgroundColor,textFormat)",
            }
        },
        *width_requests,
        {
            "updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": len(column_widths), "endIndex": total_columns},
                "properties": {"hiddenByUser": True},
                "fields": "hiddenByUser",
            }
        },
    ]


def _formula_rule_request(sheet_id: int, first_row: int, columns: int, formula: str, background: dict) -> dict:
    return {
        "addConditionalFormatRule": {
            "index": 0,
            "rule": {
                "ranges": [{"sheetId": sheet_id, "startRowIndex": first_row, "startColumnIndex": 0, "endColumnIndex": columns}],
                "booleanRule": {
                    "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]},
                    "format": {"backgroundColor": background},
                },
            },
        }
    }


def schedule_layout_requests(sheet_id: int, existing_rules: int = 0) -> list[dict]:
    """Google batchUpdate requests that make the "Расписание" sheet readable. The rows themselves are not touched.

    Days are told apart by colour, never by separator rows: `restore_from_sheets` reads this sheet row by row.
    """
    columns = len(SCHEDULE_COLUMN_WIDTHS)
    return [
        *_table_layout_requests(sheet_id, existing_rules, SCHEDULE_COLUMN_WIDTHS, len(SCHEDULE_HEADER)),
        # No argument separators: their character depends on the spreadsheet locale.
        _formula_rule_request(sheet_id, 1, columns, '=($A2<>"")*ISEVEN(COUNTUNIQUE($A$2:$A2))', DAY_STRIPE),
    ]


def history_layout_requests(sheet_id: int, existing_rules: int = 0) -> list[dict]:
    """Google batchUpdate requests that make the "История" sheet readable.

    The colour rules start at the header (which matches no action): new rows are inserted right under it, and a range
    starting there could slide down with them. The formulas add conditions up because an OR() would need a separator.
    """
    action_column = chr(ord("A") + HISTORY_HEADER.index("Действие"))
    columns = len(HISTORY_COLUMN_WIDTHS)
    rules = []
    for actions, background in HISTORY_ACTION_COLOURS:
        conditions = "+".join(f'(${action_column}1="{ACTION_TITLES[action]}")' for action in actions)
        rules.append(_formula_rule_request(sheet_id, 0, columns, f"={conditions}", background))
    return [*_table_layout_requests(sheet_id, existing_rules, HISTORY_COLUMN_WIDTHS, len(HISTORY_HEADER)), *rules]


def build_grid_rows(
    window_start: int, window_end: int, date_hours: dict[date, tuple[int, int]] | None = None
) -> list[list[str]]:
    """The "Сетка" sheet as cells to enter: two weeks, one under the other, with a row per half hour of the room hours."""
    slots = range(window_start, window_end - SLOT_MINUTES + 1, SLOT_MINUTES)
    epoch = date(1899, 12, 30)  # Sheets stores calendar dates as day numbers.
    overrides = {
        (day - epoch).days: effective_booking_window((window_start, window_end), hours)
        for day, hours in (date_hours or {}).items()
    }
    # Every row is full width: an empty cell in the update clears what an older layout left there, a missing one would not.
    blank = [""] * (1 + GRID_DAYS)
    rows: list[list[str]] = [["Закрыто" if overrides else "", GRID_WARNING, *[""] * (GRID_DAYS - 1)], list(blank)]
    first_monday = ""
    for week in range(GRID_WEEKS):
        header_row = len(rows) + 1
        # WEEKDAY() of the day before is 1 on a Monday: the sheet finds the week itself, even with the bot down.
        monday = "=TODAY()-WEEKDAY(TODAY()-1)+1" if week == 0 else f"={first_monday}+{7 * week}"
        first_monday = first_monday or f"B{header_row}"
        rows.append([GRID_TIME_HEADER, monday, *[f"={_grid_column(day)}{header_row}+1" for day in range(GRID_DAYS - 1)]])
        for minute in slots:
            row = len(rows) + 1
            closed_dates = [serial for serial, (start, end) in overrides.items() if minute < start or minute + SLOT_MINUTES > end]
            rows.append([
                f"'{minute // 60:02d}:{minute % 60:02d}",
                *[_grid_cell_formula(_grid_column(day), header_row, row, closed_dates) for day in range(GRID_DAYS)],
            ])
        if week < GRID_WEEKS - 1:
            rows.append(list(blank))
    return rows


def _grid_column(day: int) -> str:
    return chr(ord("B") + day)


def _grid_cell_formula(column: str, header_row: int, row: int, closed_dates: list[int]) -> str:
    """The name of the booking covering this day and half hour, or nothing.

    Every function here takes a single argument, because the argument separator depends on the spreadsheet locale.
    SUMPRODUCT gives the row of the booking; for a free slot that is 0, and the reference to row 0 is an error IFERROR hides.
    """

    def source(name: str) -> str:
        letter = chr(ord("A") + SCHEDULE_HEADER.index(name))
        return f"'{SCHEDULE_SHEET}'!${letter}$2:${letter}${GRID_SOURCE_LAST_ROW}"

    owner = chr(ord("A") + SCHEDULE_HEADER.index("Номер"))
    formula = (
        f"""=IFERROR(INDIRECT("'{SCHEDULE_SHEET}'!{owner}"&SUMPRODUCT("""
        f"""(IFERROR({source("Дата")}+0)={column}${header_row})"""
        f"""*({source("Начало")}<=$A{row})"""
        f"""*({source("Конец")}>$A{row})"""
        f"""*ROW({source("Дата")}))))"""
    )
    if closed_dates:
        # Lookup the label in A1 only when this column's rolling header matches an unavailable date.
        matches = "+".join(f"({column}${header_row}={serial})" for serial in closed_dates)
        formula += f'&IFERROR(INDIRECT("A"&(1/({matches}))))'
    return formula


def _slot_rule(sheet_id: int, first_row: int, slots: int, kind: str, value: str, background: dict) -> dict:
    return {
        "addConditionalFormatRule": {
            "index": 0,
            "rule": {
                "ranges": [
                    {
                        "sheetId": sheet_id,
                        "startRowIndex": first_row,
                        "endRowIndex": first_row + slots,
                        "startColumnIndex": 1,
                        "endColumnIndex": 1 + GRID_DAYS,
                    }
                ],
                "booleanRule": {"condition": {"type": kind, "values": [{"userEnteredValue": value}]}, "format": {"backgroundColor": background}},
            },
        }
    }


def grid_layout_requests(
    sheet_id: int, rows: list[list[str]], existing_rules: int = 0, existing_protections: Sequence[int] = ()
) -> list[dict]:
    """Google batchUpdate requests for the look of the "Сетка" sheet; what an earlier run set is removed first.

    The kind of a booking is read from its label: a rule is added on top of the previous ones and the first match wins, so
    the band colour goes first and catches what is neither personal nor staff.
    """
    week_rows = [index for index, row in enumerate(rows) if row[0] == GRID_TIME_HEADER]
    slots = sum(row[0].startswith("'") for row in rows) // GRID_WEEKS
    columns = 1 + GRID_DAYS
    day_widths = [GRID_TIME_WIDTH, *[GRID_DAY_WIDTH] * GRID_DAYS]
    rules = []
    for week_row in week_rows:
        first_row = week_row + 1
        rules += [
            _slot_rule(sheet_id, first_row, slots, "CUSTOM_FORMULA", f'=B{first_row + 1}<>""', GRID_BAND_COLOUR),
            _slot_rule(sheet_id, first_row, slots, "TEXT_EQ", STAFF_LABEL, GRID_STAFF_COLOUR),
            _slot_rule(sheet_id, first_row, slots, "TEXT_STARTS_WITH", PERSONAL_LABEL_PREFIX, GRID_PERSONAL_COLOUR),
        ]
    week_headers = [
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": week_row, "endRowIndex": week_row + 1, "startColumnIndex": 0, "endColumnIndex": columns},
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": HEADER_BACKGROUND,
                        "textFormat": {"bold": True, "foregroundColor": WHITE},
                        "horizontalAlignment": "CENTER",
                        "numberFormat": {"type": "DATE", "pattern": "ddd dd.mm"},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment,numberFormat)",
            }
        }
        for week_row in week_rows
    ]
    return [
        *[{"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": 0}} for _ in range(existing_rules)],
        *[{"deleteProtectedRange": {"protectedRangeId": protection}} for protection in existing_protections],
        # New room hours move the second week, so whatever an older layout painted has to go.
        {"repeatCell": {"range": {"sheetId": sheet_id}, "cell": {}, "fields": "userEnteredFormat"}},
        {"updateSheetProperties": {"properties": {"sheetId": sheet_id, "index": 0}, "fields": "index"}},
        {
            "updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {"frozenColumnCount": 1}},
                "fields": "gridProperties.frozenColumnCount",
            }
        },
        *[
            {
                "updateDimensionProperties": {
                    "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": index, "endIndex": index + 1},
                    "properties": {"pixelSize": width},
                    "fields": "pixelSize",
                }
            }
            for index, width in enumerate(day_widths)
        ],
        # Column A stays out: Google refuses to merge frozen and unfrozen columns.
        {
            "mergeCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 1, "endColumnIndex": columns},
                "mergeType": "MERGE_ALL",
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 1, "endColumnIndex": columns},
                "cell": {"userEnteredFormat": {"backgroundColor": GRID_WARNING_COLOUR, "textFormat": {"bold": True}, "wrapStrategy": "WRAP"}},
                "fields": "userEnteredFormat(backgroundColor,textFormat,wrapStrategy)",
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": week_rows[0], "startColumnIndex": 1, "endColumnIndex": columns},
                "cell": {"userEnteredFormat": {"textFormat": {"fontSize": 9}, "wrapStrategy": "CLIP"}},
                "fields": "userEnteredFormat(textFormat,wrapStrategy)",
            }
        },
        *week_headers,
        *rules,
        {"addProtectedRange": {"protectedRange": {"range": {"sheetId": sheet_id}, "description": "Сетка строится формулами", "warningOnly": False}}},
    ]


class GspreadBackend:
    """Real Google Sheets writer. All methods are blocking: call them through asyncio.to_thread."""

    def __init__(self) -> None:
        self._spreadsheet = None
        self._schedule_layout_done = False
        self._history_layout_done = False

    def _open(self):
        if self._spreadsheet is None:
            import gspread
            from google.oauth2.service_account import Credentials

            credentials = Credentials.from_service_account_file(settings.google_service_account_file, scopes=SCOPES)
            self._spreadsheet = gspread.authorize(credentials).open_by_key(settings.google_sheets_id)
        return self._spreadsheet

    def _worksheet(self, title: str, columns: int):
        import gspread

        spreadsheet = self._open()
        try:
            return spreadsheet.worksheet(title)
        except gspread.WorksheetNotFound:
            return spreadsheet.add_worksheet(title, rows=1000, cols=columns)

    def _replace(self, title: str, rows: list[list]) -> None:
        try:
            worksheet = self._worksheet(title, len(rows[0]))
            if len(rows) > worksheet.row_count:
                worksheet.resize(rows=len(rows))
            worksheet.update(values=rows, range_name="A1", value_input_option="RAW")
            worksheet.batch_clear([f"A{len(rows) + 1}:Z5000"])  # drop leftovers of a longer previous version
        except Exception:
            self._spreadsheet = None  # reconnect next time
            raise

    def replace_schedule(self, rows: list[list]) -> None:
        self._replace(SCHEDULE_SHEET, rows)
        self._apply_schedule_layout()

    def _sheet_metadata(self, worksheet) -> dict:
        metadata = self._open().fetch_sheet_metadata({"fields": "sheets(properties(sheetId),conditionalFormats,protectedRanges(protectedRangeId))"})
        return next((sheet for sheet in metadata["sheets"] if sheet["properties"]["sheetId"] == worksheet.id), {})

    def _send_layout(self, title: str, columns: int, build_requests) -> None:
        worksheet = self._worksheet(title, columns)
        existing = len(self._sheet_metadata(worksheet).get("conditionalFormats", []))
        self._open().batch_update({"requests": build_requests(worksheet.id, existing)})

    def _apply_schedule_layout(self) -> None:
        if self._schedule_layout_done:
            return
        try:
            self._send_layout(SCHEDULE_SHEET, len(SCHEDULE_HEADER), schedule_layout_requests)
            self._open().update_timezone(settings.timezone)
        except Exception:  # the rows are already written: a backup without its looks is still a backup
            logger.exception("Could not format the schedule sheet; will retry on the next write")
            return
        self._schedule_layout_done = True

    def _apply_history_layout(self) -> None:
        if self._history_layout_done:
            return
        try:
            self._send_layout(HISTORY_SHEET, len(HISTORY_HEADER), history_layout_requests)
        except Exception:  # the rows are already written, and sync_once must still mark them as synced
            logger.exception("Could not format the history sheet; will retry on the next write")
            return
        self._history_layout_done = True

    def replace_events(self, rows: list[list]) -> None:
        self._replace(EVENTS_SHEET, rows)

    def replace_grid(self, rows: list[list[str]]) -> None:
        try:
            worksheet = self._worksheet(GRID_SHEET, 1 + GRID_DAYS)
            if len(rows) > worksheet.row_count:
                worksheet.resize(rows=len(rows))
            worksheet.update(values=rows, range_name="A1", value_input_option="USER_ENTERED")
            worksheet.batch_clear([f"A{len(rows) + 1}:Z5000"])  # shorter room hours leave fewer rows
            metadata = self._sheet_metadata(worksheet)
            protections = [item["protectedRangeId"] for item in metadata.get("protectedRanges", [])]
            requests = grid_layout_requests(worksheet.id, rows, len(metadata.get("conditionalFormats", [])), protections)
            self._open().batch_update({"requests": requests})
        except Exception:
            self._spreadsheet = None
            raise

    def update_status(self, text: str) -> None:
        """Write the status line under the warning of the grid; the cell is the only one touched."""
        try:
            worksheet = self._worksheet(GRID_SHEET, 1 + GRID_DAYS)
            worksheet.update(values=[[text]], range_name=GRID_STATUS_CELL, value_input_option="RAW")
        except Exception:
            self._spreadsheet = None
            raise

    def read_schedule(self) -> list[list[str]]:
        try:
            return self._worksheet(SCHEDULE_SHEET, len(SCHEDULE_HEADER)).get_all_values()
        except Exception:
            self._spreadsheet = None
            raise

    def append_history(self, rows: list[list]) -> None:
        try:
            worksheet = self._worksheet(HISTORY_SHEET, len(HISTORY_HEADER))
            first_cell = worksheet.get_values("A1:A1")  # gspread 6 returns [[]] for an empty sheet, not []
            if not (first_cell and first_cell[0] and first_cell[0][0]):
                worksheet.update(values=[HISTORY_HEADER], range_name="A1", value_input_option="RAW")
            # A batch comes oldest first, so reversed it leaves the newest entry right under the header.
            worksheet.insert_rows(list(reversed(rows)), row=2, value_input_option="RAW")
        except Exception:
            self._spreadsheet = None
            raise
        self._apply_history_layout()


class _State:
    status_at: datetime | None = None  # club time of the last successful status line write
    schedule_digest: str | None = None
    events_digest: str | None = None
    grid_digest: str | None = None
    wakeup: asyncio.Event | None = None


_state = _State()


def _digest(rows: list[list]) -> str:
    return hashlib.sha1(json.dumps(rows, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


async def sync_once(session: AsyncSession, backend: SheetsBackend) -> dict:
    """Push what changed. Raises if Google is unreachable; unsynced history stays unsynced and is retried."""
    first_day = week_start_of(now_local().date())
    last_day = now_local().date() + timedelta(days=SCHEDULE_HORIZON_DAYS)
    result = await session.execute(
        select(Booking)
        .where(
            Booking.status == BookingStatus.CONFIRMED.value,
            Booking.booking_date >= first_day,
            Booking.booking_date <= last_day,
        )
        .options(*_booking_load_options())
    )
    schedule_rows = build_schedule_rows(list(result.scalars().unique()))
    summary = {"schedule_rewritten": False, "history_rows": 0, "events_rewritten": False, "grid_rewritten": False}
    digest = _digest(schedule_rows)
    if digest != _state.schedule_digest:
        await asyncio.to_thread(backend.replace_schedule, schedule_rows)
        _state.schedule_digest = digest
        summary["schedule_rewritten"] = True

    pending = list(
        (
            await session.execute(
                select(ScheduleChange)
                .where(ScheduleChange.sheets_synced_at.is_(None))
                .options(selectinload(ScheduleChange.actor))
                .order_by(ScheduleChange.id)
                .limit(HISTORY_BATCH)
            )
        ).scalars()
    )
    if pending:
        await asyncio.to_thread(backend.append_history, build_history_rows(pending))
        now = utcnow()
        for change in pending:
            change.sheets_synced_at = now
        await session.commit()
        summary["history_rows"] = len(pending)

    # Last, so that a failing concerts sheet never holds the history back; the digest is kept until the write worked.
    event_rows = build_event_rows(await _load_events(session))
    event_digest = _digest(event_rows)
    if event_digest != _state.events_digest:
        await asyncio.to_thread(backend.replace_events, event_rows)
        _state.events_digest = event_digest
        summary["events_rewritten"] = True

    # After the data, so a sheet that refuses the grid costs nothing but the grid. Bookings reach it through its formulas,
    # so it is written once per process and when the displayed hours change.
    today = now_local().date()
    monday = today - timedelta(days=today.weekday())
    date_hours = await list_date_hours(session, monday, monday + timedelta(days=GRID_WEEKS * GRID_DAYS - 1))
    grid_rows = build_grid_rows(*await get_booking_window_minutes(session), date_hours)
    grid_digest = _digest(grid_rows)
    if grid_digest != _state.grid_digest:
        await asyncio.to_thread(backend.replace_grid, grid_rows)
        _state.grid_digest = grid_digest
        summary["grid_rewritten"] = True
        _state.status_at = None  # the rebuild wiped the status row: write it again in this pass

    # Last of all, so a failing status line costs nothing else. It is no change to the data: the summary stays untouched.
    moment = now_local()
    if _state.status_at is None or moment - _state.status_at >= timedelta(seconds=STATUS_SECONDS):
        await asyncio.to_thread(backend.update_status, f"{STATUS_PREFIX}{moment:%d.%m %H:%M}")
        _state.status_at = moment
    return summary


async def _load_events(session: AsyncSession) -> list[Event]:
    cutoff = now_local().date() - timedelta(days=EVENTS_PAST_DAYS)
    result = await session.execute(
        select(Event)
        .where(Event.event_date >= cutoff)
        .options(
            selectinload(Event.applications).selectinload(EventApplication.band),
            selectinload(Event.applications).selectinload(EventApplication.members).selectinload(EventApplicationMember.user),
        )
        .execution_options(populate_existing=True)  # a long-lived session must not serve stale collections
    )
    return list(result.scalars().unique())


def _wakeup() -> asyncio.Event:
    if _state.wakeup is None:
        _state.wakeup = asyncio.Event()
    return _state.wakeup


def request_sync() -> None:
    """Called after every committed schedule change; wakes the background worker."""
    if is_enabled():
        _wakeup().set()


async def sync_worker(session_factory: async_sessionmaker[AsyncSession], backend: SheetsBackend | None = None) -> None:
    backend = backend or GspreadBackend()
    logger.info("Google Sheets sync started")
    while True:
        try:
            try:
                await asyncio.wait_for(_wakeup().wait(), timeout=POLL_SECONDS)
                await asyncio.sleep(DEBOUNCE_SECONDS)  # let a burst of changes finish
            except asyncio.TimeoutError:
                pass  # periodic safety net: also retries after a failed attempt
            _wakeup().clear()
            async with session_factory() as session:
                summary = await sync_once(session, backend)
            if any(summary.values()):
                logger.info("Google Sheets synced: %s", summary)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Google Sheets sync failed; will retry")
            await asyncio.sleep(RETRY_SECONDS)
