#!/bin/bash
#
# Build the PostgreSQL version with custom patches
#
# Usage: ./build.sh [SRC_DIR] [PREFIX]
#   SRC_DIR  PostgreSQL source tree to create (default: ./postgresql)
#   PREFIX   installation prefix (default: SRC_DIR/install)

set -euo pipefail

PG_TAG=REL_17_8
UPSTREAM=https://github.com/postgres/postgres.git

HERE=$(cd "$(dirname "$0")" && pwd)
SRC=${1:-$HERE/postgresql}
SRC=$(mkdir -p "$SRC" && cd "$SRC" && pwd)
PREFIX=${2:-$SRC/install}
JOBS=${JOBS:-$(nproc)}

LIBBPF_CFLAGS=${LIBBPF_CFLAGS-$(pkg-config --cflags libbpf)}
LIBBPF_LIBS=${LIBBPF_LIBS-$(pkg-config --libs libbpf)}

if [ -e "$SRC/.git" ]; then
	echo "$SRC already exists, not touching it" >&2
	exit 1
fi

git clone -q --depth 1 --branch "$PG_TAG" "$UPSTREAM" "$SRC"
git -C "$SRC" switch -q -c sched_ext

git -C "$SRC" config user.name build.sh
git -C "$SRC" config user.email build.sh@localhost
git -C "$SRC" am -q "$HERE"/patches/*.patch

cd "$SRC"
# shellcheck disable=SC2086 # CONFIGURE_ARGS is a list of arguments
./configure --prefix="$PREFIX" \
	CPPFLAGS="-DENABLE_SPINLOCK_OWNER_TRACKING $LIBBPF_CFLAGS" \
	LIBS="$LIBBPF_LIBS" \
	${CONFIGURE_ARGS:-}
make -j"$JOBS" -s
make -s install

echo "Installed into $PREFIX"
