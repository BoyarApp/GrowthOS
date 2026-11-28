#!/usr/bin/env sh
set -eu
backup_dir=${1:?Usage: scripts/restore.sh /absolute/backup/directory --confirm-empty-target}
test "${2:-}" = '--confirm-empty-target' || { printf '%s\n' 'Restore only into a new empty deployment; confirmation flag required.'; exit 2; }
test -f "$backup_dir/database.dump"
test -f "$backup_dir/assets.tar.gz"
docker compose stop api worker maintenance scheduler
table_count=$(docker compose exec -T db psql -U growthos -d growthos -Atc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'")
test "$table_count" = '0' || { printf '%s\n' 'Restore refused: target database is not empty.'; exit 2; }
docker compose exec -T db pg_restore -U growthos -d growthos --no-owner --exit-on-error < "$backup_dir/database.dump"
docker compose run --rm --no-deps -T api tar -C /app/var -xzf - < "$backup_dir/assets.tar.gz"
printf '%s\n' 'Restore completed. Verify the original encryption key is configured, then start api/worker/maintenance/scheduler.'
