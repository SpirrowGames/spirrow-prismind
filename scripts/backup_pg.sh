#!/usr/bin/env bash
# Daily dump of the Prismind memory database (memory_server_type = "postgres").
#
# Design: spirrow-prismind/T-prismind-memory-server-url-hits-mcp-proxy
# msg-1114 §3-6, revised by msg-1116 (Obj-54-6, Obj-54-10) and msg-1157
# (Obj-55-2, Obj-55-7).
#
#   backup_pg.sh <backup-dir> <password-file> [container] [db] [user]
#
# - Connects as the app role (default prismind_app), never as the superuser.
#   The password is read inside the container from stdin and exported as
#   PGPASSWORD there; it never appears in an argument or in the output.
# - <backup-dir> must already exist as a real directory (not a symlink)
#   owned by the user running this script with mode 0700; otherwise nothing
#   is written and the script exits 1.
# - umask 077, and the dump is written to a mktemp file inside that
#   directory, so it is 0600 from the moment it exists. A failed dump
#   removes the temporary file this run created (and nothing else); only a
#   successful dump is renamed to prismind-YYYYmmdd-HHMMSS.dump.
# - pg_dump -Fc is already compressed; nothing is gzipped on top.
# - Nothing is ever deleted by age: retention is a separate decision.
# - The password file holds one line ending in a newline.
set -euo pipefail
umask 077

if [ "$#" -lt 2 ]; then
  echo "usage: $0 <backup-dir> <password-file> [container] [db] [user]" >&2
  exit 2
fi
DIR="$1"
PWFILE="$2"
CONTAINER="${3:-infra-postgres}"
DB="${4:-prismind}"
DBUSER="${5:-prismind_app}"

fail() { echo "backup_pg: $*" >&2; exit 1; }

[ -d "$DIR" ] && [ ! -L "$DIR" ] || fail "backup dir must be a directory, not a symlink: $DIR"
[ "$(stat -c %u "$DIR")" = "$(id -u)" ] || fail "backup dir must be owned by $(id -un): $DIR"
[ "$(stat -c %a "$DIR")" = "700" ] || fail "backup dir must have mode 0700: $DIR"
[ -f "$PWFILE" ] && [ ! -L "$PWFILE" ] || fail "password file must be a regular file, not a symlink"
[ "$(stat -c %u "$PWFILE")" = "$(id -u)" ] || fail "password file must be owned by $(id -un)"
case "$(stat -c %a "$PWFILE")" in 600|400) ;; *) fail "password file must have mode 0600" ;; esac

TMP="$(mktemp "$DIR/.prismind-dump.XXXXXX")"
DONE=0
cleanup() { if [ "$DONE" != 1 ]; then rm -f -- "$TMP"; fi; }
trap cleanup EXIT

# shellcheck disable=SC2016  # expanded inside the container, on purpose
docker exec -i "$CONTAINER" sh -c \
  'IFS= read -r PGPASSWORD && export PGPASSWORD && exec pg_dump -h 127.0.0.1 -U "$1" -d "$2" -Fc' \
  sh "$DBUSER" "$DB" < "$PWFILE" > "$TMP" \
  || fail "pg_dump failed; no backup written"
[ -s "$TMP" ] || fail "pg_dump produced an empty file; no backup written"

FINAL="$DIR/prismind-$(date +%Y%m%d-%H%M%S).dump"
mv -n -- "$TMP" "$FINAL"
[ -e "$TMP" ] && fail "refusing to overwrite an existing backup: $FINAL"
DONE=1
echo "backup_pg: wrote $FINAL ($(stat -c %s "$FINAL") bytes)"
