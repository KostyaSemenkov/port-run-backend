#!/bin/bash
set -eu

if [[ -n "${DATABASE_URL:-}" ]]; then
    exec python3 /app/server.py
fi

postgres_pid=
api_pid=

shutdown() {
    trap '' TERM INT
    if [[ -n "$api_pid" ]]; then kill -TERM "$api_pid" 2>/dev/null || true; fi
    if [[ -n "$postgres_pid" ]]; then kill -INT "$postgres_pid" 2>/dev/null || true; fi
    if [[ -n "$api_pid" ]]; then wait "$api_pid" 2>/dev/null || true; fi
    if [[ -n "$postgres_pid" ]]; then wait "$postgres_pid" 2>/dev/null || true; fi
}
trap shutdown EXIT
trap 'exit 0' TERM INT

if [[ ! -d "$PGDATA" ]]; then
    # Promote the cluster only after initdb has completed. An interrupted first
    # start leaves just this staging directory inside the persistent volume.
    staging=/var/lib/postgresql/data/.game-init
    rm -rf -- "$staging"
    initdb -D "$staging" --encoding=UTF8 --auth-local=peer --auth-host=scram-sha-256
    mv -T -- "$staging" "$PGDATA"
fi

postgres -D "$PGDATA" -c listen_addresses='' -c unix_socket_directories="$PGHOST" &
postgres_pid=$!
until pg_isready -q -d postgres; do
    if ! kill -0 "$postgres_pid" 2>/dev/null; then
        echo "PostgreSQL exited during startup." >&2
        exit 1
    fi
    sleep 0.2
done

database_exists=$(psql -XAt -v ON_ERROR_STOP=1 -d postgres -c "SELECT 1 FROM pg_database WHERE datname = 'portrun'")
if [[ "$database_exists" != 1 ]]; then
    createdb portrun
fi

python3 /app/server.py &
api_pid=$!
wait -n "$postgres_pid" "$api_pid" || true
echo "The API or PostgreSQL exited unexpectedly." >&2
exit 1
