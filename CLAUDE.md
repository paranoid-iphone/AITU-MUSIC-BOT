# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Telegram bot (aiogram) + FastAPI backend that plans a shared rehearsal room for several club groups. `README.md` has the
user-facing description (roles, weekly flow, Sheets setup, env vars); this file covers what you need to change the code.

## Commands

```bash
pip install -r requirements-dev.txt     # runtime + pytest, pytest-asyncio, aiosqlite
pytest                                  # whole suite (asyncio_mode=auto, tests/ only)
pytest tests/test_allocator.py -k name  # single file / single test
python -m compileall -q app             # quick syntax check after bulk edits
alembic upgrade head                    # manual migration run (the backend does it on start); alembic check = drift

cp .env.example .env && docker compose up -d --build   # prod: db(postgres) + redis + backend + ngrok + bot + backup
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build   # dev overlay: .:/app mounts + uvicorn --reload
```

`docker-compose.yml` is the production config (code in the image, only `./secrets` mounted into the backend,
`restart: unless-stopped`, healthchecks on db/redis/backend with `service_healthy` ordering, Redis AOF on `redis_data`,
rotated json logs). Anything that needs the working tree mounted belongs in `docker-compose.dev.yml`.

The `backup` service runs `ops/pg_backup.sh` (pg_dump into `./backups` with rotation; README has the restore order).
`.gitattributes` keeps `*.sh` on LF, which the Alpine `sh` in the container needs.

Backend: `uvicorn app.main:app` (port 8001 on the host in compose, docs at `/docs`). Bot: `python -m app.bot.main`.
There is no linter configured.

## Architecture

Two processes share one codebase and talk over HTTP + Redis:

- **Backend** (`app/main.py`, `app/api/routes/`, `app/services/`): all business rules live in `app/services/`; routes are
  thin. Every route except `/health` and `/webapp/*` requires `X-Internal-Token`. The Telegram Mini App is vanilla-JS
  static files in `app/webapp/static/` (served at `/webapp/static`, entry `/webapp/schedule`) talking to
  `app/api/routes/webapp.py` (`/webapp/api/*`: `schedule` (public read), `me`, `locales/{lang}`, `limits`, `my-bands`, `bookings` + `my-bookings` + `priority`, `move-requests*`,
  `waitlist*`, `bands*` for the signed-in member). Those routes authenticate with the
  signed `X-Telegram-Init-Data` header via `api/webapp_auth.py` (`core/telegram_auth.py` validates it; use
  `fresh_webapp_user`, 1 h max age, for anything that mutates) and take their strings from the `webapp.*` keys of
  `app/locales/*.json`. The words `app.js` writes itself are Russian inside `tx("…{0}…", value)`; the Russian text is the key
  `webapp.tx.<text>` (ru maps it to itself, en/kz translate it, placeholders kept). Texts kept in constants are marked `N_("…")` and
  shown with `tx(value)`; `plural()` looks up `webapp.tx.<one|few|many>` (en `one|many`, kz one form). `tests/test_webapp_translations.py`
  fails on a `tx`/`N_`/plural text without a translation and on translations nothing uses any more. Data the client shows is language-neutral: the API sends `owner_kind` (`band|personal|staff`) / `owner_person`,
  `actor_is_system` and structured history reasons (`reason_code`, `reason_by`, `reason_title`) next to the Russian text (which the bot and
  Sheets use), and `app.js` builds the label from `webapp.label.*`. Errors carry a code: `services/errors.describe_error` maps the English
  message of a `ServiceError` to `{"detail", "code", "params"}` (`main.py` handler); the client shows `webapp.error.code.<code>`. A new
  user-facing error message needs an entry in `_FIXED_MESSAGES` / `_NUMBERED_MESSAGES` and the three locale keys, or it stays English
  (`tests/test_error_codes.py` catches reworded messages and missing translations). `app.js` shows a thin loading bar for slow calls, sends
  identical in-flight writes once (double tap) and turns a 401 into "session expired" (`loadFailureText`). The Help screen's pictures are `app/webapp/static/help/<lang>/<topic>.jpg`, real screens of a demo club; retake them after
  visible UI changes with `bash scripts/help_shots/run.sh` (frozen 14:30 clock, needs Node + Playwright and Pillow). The bot sets the chat menu button to the Mini App on startup (`bot/menu_button.py`). A middleware hides everything but
  `/webapp/*` and `/health` from requests carrying `X-Forwarded-Host` (i.e. coming through the ngrok tunnel).
- **Bot** (`app/bot/`): never touches the DB. It calls the backend through `BackendClient` (`api_client.py`), which turns
  HTTP errors into `RuntimeError(detail)`. Feature routers (`handlers_planning/repeat/move/waitlist`) are included
  **before** the main `handlers.router` because the latter has catch-all fallback handlers. FSM state is in Redis.
  User-facing strings go through `i18n.py` / `app/locales/{ru,en,kz}.json`. Booking rehearsals and managing bands happen
  only in the Mini App: the bot's Репетиции/Коллективы menus and the `start=join_<code>` deep link just offer `web_app`
  buttons (`keyboards.mini_app_*`; a web_app button cannot carry `start_param`, so the target goes in `?screen=` / `?join=`,
  which `app.js` reads). Band invite links are `t.me/<bot>?start=join_<code>`: the backend learns the bot's username once via
  `getMe` (`core/bot_identity.py`, a failure hides the links for 60 s) and sends it as `bot_username` in `/me`; tests get a
  fixed one from the autouse `bot_username` fixture. Callbacks of the removed flows are caught by `legacy_flow_button` in `handlers.py`.
  Registration requests, user moderation and the roles constructor also live only in the Mini App ("Админ" tab,
  `app/api/routes/webapp_admin.py` → `/webapp/api/admin/*`, `?screen=admin&tab=requests|users|roles`); the bot's admin
  menu has `web_app` buttons for them. `webapp_admin.py` also serves `settings*` (days, window, limits, personal, `registration-notify`), `history` and `actions`.
  The user-facing notifications for approve / reject / role changes (giving or taking a role)
  are queued by the services (`services/users.py`, `services/roles.py`), so every caller must publish with
  `outbox.commit_and_publish`. Taking the room (DSVR priority, staff booking), editing or cancelling any booking, the days /
  room hours / limits / personal-rehearsal settings and the schedule history are Mini App only too (the booking form and the
  "Настройки" / "История" admin tabs); the bot keeps just the concerts, the admin band list, the action journal and
  weekly-planning admin screens. Stale buttons and reply-keyboard texts of the removed admin flows are listed in
  `LEGACY_MINI_APP_SCREENS["admin"]` / `REMOVED_ADMIN_TEXTS`: add new removals there, and keep prefixes narrow (`admin:` as a
  whole would also swallow `admin:back`).
- **Backend → bot notifications:** services call `outbox.queue_notification` / `queue_schedule_changed` on the session
  and then `outbox.commit_and_publish(session)`. `queue_*` add an `OutboxEvent` row (`outbox_events`) to the session, so the event commits or
  rolls back with the change; after the commit it is pushed to the Redis list `bot:outbox` and stamped `published_at`. The
  APScheduler job `run_outbox_retry` (every 30 s) re-pushes committed events that missed Redis and purges published rows after 7 days.
  The bot takes events with `BLMOVE` into `bot:outbox:processing` and `LREM`s them after delivery (`bot/outbox_delivery.py`; unfinished ones are
  moved back on start), so delivery is at least once; `TelegramRetryAfter` is waited out and the same event retried. `outbox_worker` in
  `app/bot/main.py` also refreshes schedule menus once per burst, in a background task via `bot/menu_refresh.py`, throttled and
  honouring `RetryAfter`). Whatever changes what the schedule image shows must queue `schedule_changed`; handlers never refresh menus themselves. In tests
  `outbox.publish` is monkeypatched to collect events (see `tests/conftest.py`).

### Booking model and weekly planning

The default model is a sliding two-week window (`bookings.BOOKING_DAYS = 14`, `WEEKLY_PLANNING_ENABLED=false`, the default;
the bot's schedule picture still shows 7 days, `SCHEDULE_DAYS`); the bot hides the planning
buttons and `plan:*` entry points then (`settings.weekly_planning_enabled` is read by the bot process too). The optional
`club_settings` key `max_future_bookings_per_band` (0 = off) caps a band's not-yet-started bookings in `create_booking`.
Where the Mini App's grid starts is each person's own choice, not a rule: the switch «С сегодня / С понедельника» above the
grid (kept in Telegram `CloudStorage`, key `grid_start`, localStorage outside Telegram) asks `/webapp/api/schedule?from=monday`,
which adds this week's days already over with their rehearsals (`list_schedule(since=)`, rows `past`, never `can_manage`).
What can be booked stays the same either way.
Admins widen or narrow the window by date (Settings → «Даты записи», `PUT /webapp/api/admin/settings/dates` →
`admin.update_date_states`): `club_settings` rows `booking_day:<date>` = `open` (bookable beyond the two weeks, even on a weekday
closed in the settings) or `closed:<reason>` (nobody books it; shown like a closed weekday, bookings made before stay and the
answer counts them). `bookings.open_days()` is what the grid shows (the 14 days, then the opened dates, up to `MAX_DAYS_AHEAD`);
`_ensure_booking_range_valid` / `list_available_slots` / `list_day_closures` read the marks. Because dates can open weeks ahead,
a band's weekly limit counts the **calendar week** (Mon–Sun) of the booking's date, played rehearsals included
(`get_band_booked_minutes_in_window(..., target_date=)`): pass the date whenever there is one.
Users with `notifications_enabled=False` are skipped when queuing notifications (history is still written).
"Repeat next week" (from when the window was 7 days; the slot a week later is bookable at once now, the offer still helps): an
APScheduler interval job (`run_repeat_offers`, every 5 min, always on) calls `services/repeat_offers.offer_repeats`: for bookings
that started in the last 2 h with a free slot +7 days it sets `bookings.repeat_offered_at` and queues a `repeat_offer` outbox event
(text + button). The bot sends it with a `repeat:<booking_id>` button; `handlers_repeat.py` calls `POST /bookings/{id}/repeat`
(`repeat_offers.repeat_booking` → `create_booking`, the date is derived server-side).

Rehearsal reminders: the job `run_rehearsal_reminders` (every 5 min) calls `services/reminders.send_reminders`, which queues a
`rehearsal_reminder` outbox event at the moments each person chose in the Mini App profile (`users.reminder_offsets`: `evening` =
`EVENING_AT` 20:00 the day before, and/or 180 / 120 / 60 / 30 min ahead; default `evening,120`), to the band's members and
responsible person (the author for a personal booking; staff skipped). `reminder_sends` (booking, user, kind) remembers what went out;
several moments due at once make one message; `update_booking` deletes those rows (and the old `reminded_*_at` marks) when the slot moves.
Recipients need `notifications_enabled` and `users.rehearsal_reminders_enabled`. The bot shows the reminder with a `reminders:off`
button (`handlers_reminders.py`) and a `profile:reminders` switch in the profile.

"Ask to move": a member who needs a slot held by someone else's booking proposes a free slot of the same length
(`services/move_requests.py`, table `move_requests`). The band's responsible person gets a
`move_request` outbox event (buttons `move:accept|decline:<id>`, handled by `handlers_move.py` → internal
`/move-requests/{id}/accept|decline`); the Mini App has the card button and a "requests" section on "Мои брони"
(`/webapp/api/move-requests*`). Whoever may manage the booking, or is the band's responsible person, can answer. Accepting
moves the booking through `update_booking(authorized=True, commit=False)` so history/Sheets/notifications behave as for
any edit, and the request status commits in the same transaction; nothing is booked for the requester. Requests expire
after 24 h or at the booking's start (APScheduler job `expire_move_requests`, plus a lazy check on every answer).

Waiting list: a member can queue for the exact range of an occupied, non-staff booking, for one of their bands or as a
personal rehearsal (`services/waitlist.py`, table `waitlist_entries`; max 5 per person).
`bookings.delete_booking` and `update_booking` (old slot)
call `_offer_freed` → `waitlist.notify_freed` before committing: every waiter whose range is now entirely free gets a
`waitlist_offer` outbox event (button `waitlist:take:<id>`, `handlers_waitlist.py` → internal `/waitlist/{id}/take`; the
Mini App has "Встать в очередь" on a booking card and a section on "Мои брони" → `/webapp/api/waitlist*`). Nothing is
reserved: the first `take` wins, which deletes the entry and runs `create_booking` in one transaction (a failed take rolls
back and the entry stays). Entries are dropped when their start passes (`cleanup_waitlist` job, lazily on listing), when
the band is deleted or the member removed from it.

The opt-in weekly mode: `services/planning.py` stores weekly requests (up to 5 priority windows) and runs the allocation; `services/allocator.py`
is the **pure** algorithm (no DB) — keep it that way and unit-test it directly. `services/weeks.py` holds week/deadline
math; days of a week that is still "collecting" are closed for manual booking (`is_date_open_for_booking`).
A cron job (APScheduler, started in `on_startup`) runs the allocation on Sunday at `ALLOCATION_TIME`;
`catch_up_allocations` runs on startup for missed weeks. `WEEKLY_PLANNING_ENABLED=false` skips that job and the
closing of future days (the scheduler itself still runs for the repeat-offer job).

### Mini App of the club mockup (`webapp_club.py`, migration 0007)

The interface is the approved club mockup (`app/webapp/static`); `routes/webapp_club.py` serves what it needs beyond the older
endpoints. A newcomer registers in the app (`POST /register` → `users.register_from_app`: name, study group, language and the band
to join by code or to create, kept in `users.pending_band_*` until approval; outbox `registration` → `notify_admins_about_app_registration`).
`approve_user` applies the pending band (`_apply_pending_band`: join with a band-news notice to members, or create the band) and tells
the person. `services/notices.tell` stores an `app_notices` row shown above the schedule (`/notices`) and sends it through the bot when
notifications are on (band news also need `band_notifications_enabled`). Pending viewers may read `/notices` and the dress banner and
change their own name, group and language (`fresh_webapp_identity`). "Mine" in the app is the viewer's bands' and personal
rehearsals only (`webapp._own_rows`: no staff time, no band they do not play in). In the app whoever booked answers for a rehearsal
(`_contacts`: `responsible_*` = the booker, `contact_alt` when they have no @tag); editing a booking may move it to another band or make
it personal (`update_booking(change_owner=True)`, `owner_options`); `bookings.manage` holders may book past a band's weekly limit
(«сверх лимита» in the history). The admin user list puts applications first, oldest first.

Concerts in the app (`routes/webapp_concerts.py` → `services/concerts.py`, migration 0009): an `Event` has `stage`
(`applications → review → published → order`; a past date reads as `done`), dress rehearsal day/from/to, `limits` (numbers per person
per instrument `category()`: вокал/гитара/бас/барабаны/клавишные, 0 = none) and `running_order` / `announced_order`. A number is an
`EventApplication` with `video`, `status` (`submitted|review|passed|rework|rejected`) and `comment`; a band may submit several, a solo
number has no band, and deleting a band keeps the numbers of past concerts under `band_title`. Admins are `events.manage`; publishing
the list, the order (later only the numbers that moved) and the dress time tell people through `notices.tell` (keys `concert.*`) and
write `event.*` to the action journal. Leaving `applications` also closes the old `Event.status`, which the bot's own concert flow reads.
The history shows passed numbers of past concerts plus `PersonalEventHistory`; photos (`history_photos`, shrunk to JPEG by the client,
sent as data URLs, at most 12 per row) are served at `/webapp/photos/<token>` without the signed header, the random token being the key.

Taking the room for the club: in the Mini App a holder of `bookings.priority` selects free time, «Записаться» and picks «Занято клубом
(стафф)» under «Для кого» (`CLUB` in `app.js`), with a reason; that posts to `/priority`. The grid has no separate mode, so the app
only takes free time. On the server `create_priority_booking` never asks the owners: a rehearsal inside the closed time
is cancelled (`preempted`), one that sticks out is shortened to what is left and one around it is split in two (`updated` + a new
`created` piece). `/priority/preview` returns each row's `outcome` (`cancel|trim|split`, `pieces`) and `notice_template`, the
message its booker and band members get through `notices.tell` (`closure_notice_text`, keys `closure.*`), with `{reason}` for the
client to fill in (the app does not use the preview now; the API keeps it).

The admin's «История» tab is one journal (`/admin/journal` → `services/journal.py`): schedule-history rows of the groups the viewer may
read plus, with `audit.view`, the action journal (its `booking.*` rows left out as duplicates), typed `booking|member|band|role|user|
concert|settings` (`audit_type`), with `parts` that link people (`{"person"}`) and bands. `log_action(..., subject_id=users.id)` names
who an action was about: the journal's person filter uses it, and a description that names them with `audit.who(user)` gets that name
turned into a link. New actions should pass both. «Часы» (`/admin/hours?week=0..-3`, `services/hours.py`) adds up each person's
non-staff bookings per calendar week (a band's rehearsal counts to whoever booked it).

### Moderation side effects, registration notices, journals

`ban_user` and `soft_delete_user` call `users._release_holdings`: future personal bookings are cancelled through `record_change`
(reason «Пользователь заблокирован/удалён»), the member's `WaitlistEntry` rows are deleted, their pending `MoveRequest`s are cancelled and
the freed time goes through `_offer_freed`. Band bookings and memberships stay. Renaming something the schedule image prints
(`bands.update_band_name`, `users.update_profile`, a changed username, a deleted user) queues `schedule_changed`.

Registration notices: the club setting `registration_notify_mode` (`chat` default | `mini_app` | `off`, `admin.get/update_registration_notify_mode`, changed in
the Settings tab) is read by the bot (`BackendClient.registration_notify_mode`) in `notify_admins_about_registration`; unreachable backend = `chat`.
On start the bot also sends each moderator one digest ("requests waiting: N" plus a Mini App button, `bot/registration_digest.py`) from
`GET /users/registration-digest` (`users.pending_registration_counts`, per moderator and scope), so requests that arrived while it was down are not lost;
the mode `off` silences it.

Journals: `AuditLog` is written with `audit.log_action` (action = `category.verb`; `AUDIT_CATEGORIES` lists the categories) and read with
`audit.list_actions` (cursor, text search, category); `/webapp/api/admin/actions` is for main admins only. The booking history is
`schedule_history.list_changes` (`q`, `action`, `date`, group, cursor); `ScheduleChange.booking_date` is what the date filter uses. Text
search always goes through `services/search.contains` (a literal substring: `%` and `_` are escaped). Concerts, applications and the
members' event history are `services/events.py` behind the internal `/events` routes (the bot's own concert screens; the Mini App's
concerts are `services/concerts.py`, above).

### Schedule history and Sheets backup

Every booking mutation (create/edit/cancel/DSVR takeover/auto-assign) must go through `services/schedule_history.py` so
it is recorded with before/after values; bookings are soft-cancelled, never deleted. `services/sheets_sync.py` is a
one-way background worker (started in `on_startup`, triggered by `request_sync()`) that rewrites the **Расписание** and **Концерты**
sheets (each only when its digest changed) and adds new rows on top of **История**; the **Сетка** timetable is formulas over **Расписание**, written once per process and when the
room hours change (the status line in its row 2, «Обновлено ботом», is rewritten by `sync_once` last, every 5 min and after each rebuild, and is not part of the summary), and every function in them takes one argument because the separator depends on the spreadsheet locale; `services/events.py` calls `request_sync()` after every committed
concert / application change; it is a no-op without `GOOGLE_SHEETS_ID`. `python -m app.tools.restore_from_sheets`
(`app/tools/`, dry-run unless `--apply`, `--csv` for an export) adds the future bookings the DB lacks from the sheet's ID
columns, never changes existing ones, and records them as the history action `restored`.

### Permissions

Staff access is permission-based. Tables `roles`, `role_permissions`, `role_assignments` (`group_id` NULL = whole club);
the catalog (`PERMISSIONS`: key → `club` | `group` scope) and the starting roles live in `services/permission_catalog.py`,
the role service (create / update / delete / assign / revoke, journal `role.*`, notifications) in `services/roles.py`.
Checks go through `services/permissions.py`: `has_permission(session, user, perm, group_id)`, `require_permission`
(`ForbiddenError("Admin access required")`), `permitted_group_ids` (`None` = every group) for lists, `holders_of` for
notification recipients, and `holds_admin_role` / `has_any_role` for the rules about the system role. Only approved users
hold anything; a `club`-scope permission counts only in an assignment without a group. Nothing is cached, so a role change
applies on the next request. Admin routes pick their guard with `reader_with` / `writer_with` (`webapp_admin.py`); the
Mini App reads `/me.permissions` through `can(perm, groupId)` and the bot gets `UserRead.is_admin` / `permissions` from
`annotate_access`.

The role «Админ» (`is_system`, the only reference to a role in code) has no `role_permissions` rows and holds the whole
catalog, so a permission added later works for admins at once; «ДСВР» and «Админ группы» are ordinary roles created by
migration `0004_roles`. To add a permission: put it in `PERMISSIONS`, add the `webapp.admin.perm.<key>` label in the three
locales, guard the code with it. Only a holder of «Админ» assigns or revokes that role, the last holder and users in
`INITIAL_ADMIN_TELEGRAM_IDS` (given the role on `/start` by `roles.ensure_initial_admin`) keep it, and `ban_user` /
`soft_delete_user` drop all assignments (`roles.revoke_all`). Tests give roles with the `grant` / `make_user(role=...)` /
`make_group_admin` fixtures.

## Gotchas

- **Schema = Alembic.** `prepare_database()` (`app/db/session.py`) runs `alembic upgrade head` (`app/db/migrate.py`) on
  every backend start, then `seed_reference_data()` (default `club_settings`, groups, initial admins: rows, not schema).
  To change the schema edit `app/db/models.py`, then `alembic revision --autogenerate -m "..."` against a database at
  `head`, and review the file. `tests/test_migrations.py` fails when the models and the revisions drift apart.
  `0001_baseline` is frozen (no model imports) and also adopts databases made by the old `create_all` + `ALTER` startup
  code; its Postgres-only legacy branch is not covered by tests.
- **Postgres vs SQLite.** Tests run on in-memory SQLite, so Postgres-specific code (the legacy branch of `0001_baseline` and the advisory
  lock `_lock_bookings` in `services/bookings.py` and `services/planning.py`) is not exercised by tests; the `session`
  fixture monkeypatches the locks away. Verify such changes against a real Postgres.
- Tests force `weekly_planning_enabled=False` because planning closes next-week days and would make date-relative tests
  depend on the weekday; planning tests opt in via the `planning_on` fixture.
- The Mini App base URL (`bot/webapp_url.py`) is `WEBAPP_BASE_URL`, else `https://<NGROK_DOMAIN>`, else the ngrok API. Logging is set up
  by `core/logging_setup.setup_logging()` (backend import and bot start; `LOG_LEVEL`); SQL echo is the separate `SQL_ECHO` flag.
- Time is club-local (`TIMEZONE`, default `Asia/Almaty`); use `core/timezone.now_local()` rather than naive `datetime.now()`. Columns such as
  `created_at` / `published_at` are naive UTC: use `core/timezone.utcnow()` (never `datetime.utcnow()`, it is deprecated). The pytest run is
  warning-free; keep it that way.
- `main.py` has no `on_event` hooks: `lifespan` calls `on_startup` / `on_shutdown` (migrations, `seed_default_schedule`, the scheduler, the Sheets
  worker). `seed_default_schedule` opens Monday–Saturday and closes Sunday, only while the `available_days` table is empty. HTTP tests do not run
  the lifespan.
- The backend refuses to start with an empty `INTERNAL_API_TOKEN`; with `ENVIRONMENT` other than `local` it must also be
  non-default and at least 32 chars (`core/config.py`). `.env.example` ships `ENVIRONMENT=production` and an empty token.
- On this Windows/Git-Bash setup the Bash tool mangles backslashes in heredocs (e.g. `\\n` becomes a real newline). For
  patch scripts or edits containing backslashes, use the Write/Edit tools instead of heredocs.

## Agent skills

### Issue tracker

Issues and specs live in GitHub Issues (`paranoid-iphone/AITU-MUSIC-BOT`, via `gh`). See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root, created when needed. See `docs/agents/domain.md`.
