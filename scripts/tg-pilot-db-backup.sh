#!/bin/bash
set -euo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

backup_dir=${TG_PILOT_DB_BACKUP_DIR:-/var/backups/tg-pilot-db/daily}
if [[ "$backup_dir" != /* ]]; then
  printf '%s\n' 'TG_PILOT_DB_BACKUP_DIR must be an absolute path.' >&2
  exit 1
fi

mkdir -p -m 0700 -- "$backup_dir"
if [[ -L "$backup_dir" || ! -O "$backup_dir" || $(stat -c %a -- "$backup_dir") != 700 ]]; then
  printf 'Backup directory must be owned by the current user and have mode 0700: %s\n' "$backup_dir" >&2
  exit 1
fi

exec 9>"$backup_dir/.lock"
if ! flock -n 9; then
  printf 'Could not lock the backup directory: %s\n' "$backup_dir" >&2
  exit 1
fi

container=$(docker ps -q \
  --filter 'label=com.docker.compose.project=tg-pilot' \
  --filter 'label=com.docker.compose.service=postgres')
if [[ ! "$container" =~ ^[0-9a-f]+$ ]]; then
  printf '%s\n' 'Expected exactly one running tg-pilot/postgres container.' >&2
  exit 1
fi

archive="$backup_dir/catalog-$(date -u +%Y%m%dT%H%M%SZ).dump"
if [[ -e "$archive" || -L "$archive" ]]; then
  printf 'Backup already exists: %s\n' "$archive" >&2
  exit 1
fi

partial=$(mktemp -- "$backup_dir/.partial.XXXXXX")
trap 'rm -f -- "$partial"' EXIT
docker exec "$container" sh -c \
  'exec pg_dump -w -Fc -U "${POSTGRES_USER:?}" -d "${POSTGRES_DB:?}"' > "$partial"
if [[ ! -s "$partial" ]]; then
  printf '%s\n' 'pg_dump returned an empty archive.' >&2
  exit 1
fi

# Read the archive through pg_restore without connecting to a database.
docker exec -i "$container" pg_restore --exit-on-error --file=/dev/null < "$partial"
mv -T -- "$partial" "$archive"
trap - EXIT

# Prune only this job's daily files, and only after saving a new archive.
find "$backup_dir" -maxdepth 1 -regextype posix-extended -type f \
  -regex '.*/catalog-[0-9]{8}T[0-9]{6}Z\.dump' -mtime +13 -delete
printf 'Backup saved: %s\n' "$archive"
