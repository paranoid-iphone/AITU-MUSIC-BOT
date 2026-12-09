"""SQLite has no advisory locks: turn them off, as the tests do."""
from app.services import bookings, planning


async def _no_lock(session):
    return None


bookings._lock_bookings = _no_lock
planning._lock_bookings = _no_lock
