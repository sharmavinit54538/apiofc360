#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077

attempts="${HEALTH_CHECK_MAX_ATTEMPTS:-30}"
interval="${HEALTH_CHECK_INTERVAL_SECONDS:-5}"
request_timeout="${HEALTH_CHECK_REQUEST_TIMEOUT_SECONDS:-10}"
[[ "$attempts" =~ ^[1-9][0-9]*$ && "$interval" =~ ^[1-9][0-9]*$ && "$request_timeout" =~ ^[1-9][0-9]*$ ]] || {
  echo '[Deploy] Invalid health check settings.' >&2; exit 1;
}

probe() {
  local url="$1" i
  for ((i=1; i<=attempts; i++)); do
    if curl --fail --silent --show-error --max-time "$request_timeout" "$url" >/dev/null; then
      return 0
    fi
    echo "[Deploy] Waiting for $url ($i/$attempts)"
    sleep "$interval"
  done
  return 1
}

docker compose run --rm --no-deps -e RUN_MIGRATIONS=false api python -c '
from app.core.config import settings
from urllib.parse import urlsplit
assert settings.ENVIRONMENT.lower() in {"production", "prod", "staging"}, "ENVIRONMENT must be production or staging"
assert not settings.DEBUG, "DEBUG must be disabled"
target = urlsplit(settings.DATABASE_URL)
assert target.hostname == "db", "External database requires an approved, verified snapshot; local pg_dump is unsafe"
assert target.username == settings.POSTGRES_USER and target.path.lstrip("/") == settings.POSTGRES_DB, "Compose backup target differs from application database"
print("[Deploy] Production settings and local database target validated")
'

docker compose up -d --wait --no-recreate db redis
backup_dir="${DEPLOY_BACKUP_DIR:-$HOME/ofc360-backups}"
mkdir -p "$backup_dir"
chmod 700 "$backup_dir"
backup_file="$backup_dir/ofc360-${GITHUB_RUN_ID:-manual}-$(date -u +%Y%m%dT%H%M%SZ).dump"
docker compose exec -T db sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$backup_file"
test -s "$backup_file"
docker compose exec -T db pg_restore --list < "$backup_file" >/dev/null
chmod 600 "$backup_file"
echo "[Deploy] Backup verified: $backup_file"

docker compose run --rm --no-deps -e RUN_MIGRATIONS=false api python scripts/run_migrations.py
docker compose run --rm --no-deps -e RUN_MIGRATIONS=false api python -c '
import asyncio
from app.db.database import engine
from app.core.readiness import check_schema
asyncio.run(check_schema(engine))
print("[Deploy] Database revision and ORM tables/columns verified")
'

docker compose up -d --force-recreate --no-build --no-deps api
probe http://127.0.0.1:8000/health/live
probe http://127.0.0.1:8000/health/ready
docker compose up -d --force-recreate --no-build --no-deps celery_worker jd_worker celery_beat
docker compose up -d --wait --no-recreate celery_worker jd_worker celery_beat
probe https://api.ofc360.com/health
echo '[Deploy] API, worker, scheduler and public readiness passed.'
