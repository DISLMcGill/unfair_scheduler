#!/bin/bash
set -euo pipefail

if [[ $1 == postgres ]]; then
    # The upstream image makes POSTGRES_USER a superuser. Keep administrative
    # access local and create a separate login for the benchmark during init.
    : "${POSTGRES_USER:?}" "${POSTGRES_DB:?}" "${POSTGRES_PASSWORD_FILE:?}"
    [[ $POSTGRES_USER != postgres ]] || { echo "Choose a non-postgres benchmark role" >&2; exit 1; }
    export UFS_ROLE="$POSTGRES_USER" POSTGRES_USER=postgres
    cidr=${UFS_CLIENT_CIDR:-all}
    if [[ $cidr != all ]]; then
        python3 -c 'import ipaddress,sys; ipaddress.ip_network(sys.argv[1])' "$cidr"
    fi
    cat >/etc/ufs-pg-hba.conf <<HBA
local all postgres peer
local all all trust
host all postgres all reject
host all all $cidr scram-sha-256
HBA
    set -- "$@" -c hba_file=/etc/ufs-pg-hba.conf -p "${PGPORT:-5432}"
fi

exec /usr/local/bin/docker-entrypoint.sh "$@"
