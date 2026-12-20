#!/bin/bash
# Called only for a newly initialized data volume by docker-entrypoint.sh.
set -euo pipefail
export PGUSER=postgres PGDATABASE="$POSTGRES_DB"
printf "\ninclude = '/opt/ufs/postgresql.conf'\n" >> "$PGDATA/postgresql.conf"

psql -Xw -v ON_ERROR_STOP=1 <<'SQL'
\getenv role UFS_ROLE
\getenv secret POSTGRES_PASSWORD
ALTER ROLE postgres PASSWORD NULL;
CREATE ROLE :"role" LOGIN PASSWORD :'secret';
GRANT CONNECT ON DATABASE :"DBNAME" TO :"role";
GRANT USAGE, CREATE ON SCHEMA public TO :"role";
SQL

# Generate just the SF1 tables used by Q17. Never put intermediate data in
# the image or make an interrupted initialization appear ready.
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
cp /opt/ufs/dists.dss .
/opt/ufs/dbgen -s 1 -T P
/opt/ufs/dbgen -s 1 -T L
psql -Xw -v ON_ERROR_STOP=1 --single-transaction -f /opt/ufs/q17.sql
touch "$PGDATA/.ufs-q17-ready"
