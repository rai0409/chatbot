#!/bin/bash
# Run in a clean environment from repository root. Never adopt a supplied URL.
set -euo pipefail
umask 077
[[ -z ${POSTGRES_URL+x} && -z ${PGDATA+x} && $# -gt 0 ]] || exit 2
export PATH=/usr/lib/postgresql/16/bin:$PATH
# Bound lock waits in the private runner. A timeout never commits a closure.
export POSTGRES_STATEMENT_TIMEOUT_MS=1200
[[ -x /usr/lib/postgresql/16/bin/initdb ]]
unset PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGSERVICE PGOPTIONS PGPASSWORD PGPASSFILE
cluster=$(mktemp -d /tmp/document-pg.XXXXXXXX)
export C2F2_PGDATA="$cluster/data" C2F2_SOCKET="$cluster/socket"
mkdir "$C2F2_SOCKET"
initdb -E UTF8 --locale=C -U acl_fixture --auth-local=trust --auth-host=reject -D "$C2F2_PGDATA" >/dev/null
cat >> "$C2F2_PGDATA/postgresql.conf" <<EOF
listen_addresses = ''
unix_socket_directories = '$C2F2_SOCKET'
unix_socket_permissions = 0700
cluster_name = 'isolated_document_fixture'
port = 5432
EOF
cleanup() {
    if [[ -e "$cluster/standby/postmaster.pid" ]]; then
        pg_ctl -D "$cluster/standby" -m fast -w stop || return 1
    fi
    if pg_ctl -D "$C2F2_PGDATA" status >/dev/null; then
        pg_ctl -D "$C2F2_PGDATA" -m fast -w stop || return 1
    fi
    rm -rf -- "$cluster"
}
trap cleanup EXIT
pg_ctl -D "$C2F2_PGDATA" -l "$C2F2_PGDATA/server.log" -w start
export POSTGRES_URL="host=$C2F2_SOCKET port=5432 user=acl_fixture dbname=postgres"
python - <<'PY'
from pathlib import Path
from integration.document_ledger_pg import verified
with verified() as conn:
    conn.execute(Path("scripts/sql/document_ledger.sql").read_text())
    print("verified private Unix socket, empty listen_addresses, PostgreSQL", conn.info.server_version)
PY
"$@"
