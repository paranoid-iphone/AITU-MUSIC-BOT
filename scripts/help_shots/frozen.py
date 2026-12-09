"""Freeze the club clock at 14:30 today, before any module copies now_local."""
import app.core.timezone as tz

_real = tz.now_local


def _fixed():
    return _real().replace(hour=14, minute=30, second=0, microsecond=0)


tz.now_local = _fixed
