#!/bin/sh
# Nightly dump of the Postings DB, keeping 14 days. Runs in the `backup` container (needs PGPASSWORD).
#   sh backup.sh          # loop forever
#   sh backup.sh --once   # single dump; exits non-zero if it fails
# Screening alerts when the newest dump is too old, so a failure here doesn't go unnoticed.
set -u
dir=${BACKUP_DIR:-/backups}

backup() {
    tmp="$dir/.partial.sql.gz"
    # Written to the side and renamed only when pg_dump succeeded, so a failed dump can't replace
    # a good one. Old dumps are pruned only after a new one is in place.
    if pg_dump -h "${PGHOST:-postgres}" -U "${PGUSER:-jobs}" -Z 6 -f "$tmp" "${PGDATABASE:-jobs}" &&
       mv "$tmp" "$dir/jobs-$(date +%F).sql.gz"; then
        find "$dir" -name 'jobs-*.sql.gz' -mtime +14 -delete
        echo "backup done"
    else
        rm -f "$tmp"
        echo "backup FAILED; older backups kept" >&2
        return 1
    fi
}

if [ "${1:-}" = "--once" ]; then backup; exit; fi
while true; do
    if backup; then sleep 86400; else sleep 3600; fi
done
