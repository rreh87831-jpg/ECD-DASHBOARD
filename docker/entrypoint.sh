#!/bin/sh
set -e

# Wait for database readiness when AUTH PostgreSQL is remote/slow to boot.
if [ "${WAIT_FOR_DB:-1}" = "1" ]; then
  max_attempts="${DB_WAIT_MAX_ATTEMPTS:-30}"
  attempt=1
  until python manage.py check --database default >/dev/null 2>&1; do
    if [ "$attempt" -ge "$max_attempts" ]; then
      echo "Database is not ready after ${max_attempts} attempts."
      exit 1
    fi
    echo "Waiting for database... (${attempt}/${max_attempts})"
    attempt=$((attempt + 1))
    sleep 2
  done
fi

if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
  python manage.py migrate --noinput
fi

if [ "${RUN_COLLECTSTATIC:-1}" = "1" ]; then
  python manage.py collectstatic --noinput
fi

exec "$@"
