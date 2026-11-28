#!/usr/bin/env sh
set -eu
backup_dir=${1:?Usage: scripts/backup.sh /absolute/backup/directory}
umask 077
mkdir -p "$backup_dir"
docker compose exec -T db pg_dump -U growthos -d growthos --format=custom > "$backup_dir/database.dump"
docker compose exec -T api tar -C /app/var -czf - assets > "$backup_dir/assets.tar.gz"
printf '%s\n' 'Database and media backup written. Store the encryption key separately in your secret vault.'
