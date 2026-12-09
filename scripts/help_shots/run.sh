#!/bin/bash
# Retake the screenshots of the Mini App's Help in every language:
#   bash scripts/help_shots/run.sh            (from the repo root; needs Python deps, Node with Playwright, Pillow)
# A demo club is seeded per language into a throwaway SQLite file, the backend runs with the clock frozen at 14:30,
# and app/webapp/static/help/<lang>/<topic>.jpg are rewritten (480 px wide; the phone frame is drawn by CSS).
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
WORK="$(mktemp -d)"
cd "$ROOT"
export DATABASE_URL="sqlite+aiosqlite:///$WORK/help.db" BOT_TOKEN="123456:TEST-TOKEN" ENVIRONMENT=local \
  INTERNAL_API_TOKEN=help-shots WEEKLY_PLANNING_ENABLED=false GOOGLE_SHEETS_ID= REDIS_URL=redis://127.0.0.1:1/0
for lang in ru en kz; do
  rm -f "$WORK/help.db"; mkdir -p "$WORK/$lang"
  PYTHONPATH="$ROOT:$HERE" python "$HERE/seed_help.py" "$lang" 2>/dev/null
  PYTHONPATH="$ROOT:$HERE" python "$HERE/server_help.py" > "$WORK/server.log" 2>&1 &
  pid=$!
  for _ in $(seq 1 40); do curl -s localhost:8012/health > /dev/null && break; sleep 0.5; done
  node "$HERE/shots_help.js" "$lang" "$WORK/$lang" || { kill $pid; exit 1; }
  kill $pid; wait $pid 2>/dev/null || true
  python - "$WORK/$lang" "$ROOT/app/webapp/static/help/$lang" <<'PY'
import os, sys
from PIL import Image
src, dst = sys.argv[1:]
os.makedirs(dst, exist_ok=True)
for name in os.listdir(src):
    im = Image.open(os.path.join(src, name)).convert("RGB")
    im = im.resize((480, round(im.height * 480 / im.width)), Image.LANCZOS)
    im.save(os.path.join(dst, name[:-4] + ".jpg"), quality=80, optimize=True, progressive=True)
PY
done
rm -rf "$WORK"
