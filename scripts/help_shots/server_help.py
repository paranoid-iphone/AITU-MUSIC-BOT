"""The backend with the clock frozen at 14:30, on port 8012, for the Help screenshots."""
import frozen  # noqa: F401  (first: before any module copies now_local)
import nolock  # noqa: F401
import uvicorn

from app.main import app

uvicorn.run(app, host="127.0.0.1", port=8012, log_level="warning")
