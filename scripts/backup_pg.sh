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
# - The password file holds one line ending in a newline; it is opened
#   without following symlinks and checked on the opened descriptor.
# - There is no re-entry flag: every run opens and validates <backup-dir>
#   before the body runs (tests/test_backup_pg_script.py::
#   test_inherited_pinned_flag_does_not_skip_selection).
# - Needs GNU coreutils (stat -c, mv -T) and python3 on the host.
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

case "$PWFILE" in /*) ;; *) fail "password file must be an absolute path" ;; esac
case "$DIR" in */) fail "backup dir must be given without a trailing slash: $DIR" ;; esac

# Pin the directory, then run the body there. The helper opens DIR with
# O_DIRECTORY|O_NOFOLLOW (a symlink as the final component is refused at
# open, not by a separate check), validates the opened descriptor (fstat:
# a directory, owned by us, mode 0700), fchdir()s to it and only then
# executes the body (everything below the __BODY__ marker of this file,
# read once here) with "bash -c". Every run goes through this helper: there
# is no flag or argument that skips it. From then on every path is relative
# to that inode, and a 0700 directory we own cannot have its entries
# swapped by anyone else (root aside).
BODY="$(sed -n '/^# __BODY__$/,$p' -- "$0")"
[ -n "$BODY" ] || fail "cannot read the backup body from $0"
exec python3 -c '
import os, stat, sys
d = sys.argv[1]
try:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
except OSError as e:
    sys.exit("backup_pg: backup dir must be a directory, not a symlink: %s (%s)" % (d, type(e).__name__))
st = os.fstat(fd)
if not stat.S_ISDIR(st.st_mode):
    sys.exit("backup_pg: backup dir must be a directory: %s" % d)
if st.st_uid != os.geteuid():
    sys.exit("backup_pg: backup dir must be owned by the user running the backup: %s" % d)
if stat.S_IMODE(st.st_mode) != 0o700:
    sys.exit("backup_pg: backup dir must have mode 0700: %s" % d)
os.fchdir(fd)
os.close(fd)
os.execvp("bash", ["bash", "-c", sys.argv[2], "backup_pg"] + sys.argv[3:])
' "$DIR" "$BODY" "$DIR" "$PWFILE" "$CONTAINER" "$DB" "$DBUSER"

# __BODY__
# Runs in the pinned directory with $1..$5 = DIR PWFILE CONTAINER DB DBUSER.
set -euo pipefail
umask 077
DIR="$1"; PWFILE="$2"; CONTAINER="$3"; DB="$4"; DBUSER="$5"
fail() { echo "backup_pg: $*" >&2; exit 1; }

# The password is read by a helper that opens the file with O_NOFOLLOW and
# O_NONBLOCK and checks the opened descriptor (fstat): regular file, owned
# by us, no bits outside 0600, one line ending in a newline. It writes the
# line to the pipe only; the password is never an argument.
read_password() {
  python3 -c '
import os, stat, sys
p = sys.argv[1]
try:
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except OSError as e:
    sys.exit("password file cannot be opened (a symlink is refused): %s" % type(e).__name__)
st = os.fstat(fd)
if not stat.S_ISREG(st.st_mode):
    sys.exit("password file must be a regular file")
if st.st_uid != os.geteuid():
    sys.exit("password file must be owned by the service user")
if stat.S_IMODE(st.st_mode) & ~0o600:
    sys.exit("password file must have mode 0600")
chunks = []
while True:  # read through EOF, as the backend does
    chunk = os.read(fd, 65536)
    if not chunk:
        break
    chunks.append(chunk)
os.close(fd)
data = b"".join(chunks)
try:
    data.decode("utf-8")
except UnicodeDecodeError:
    sys.exit("password file is not UTF-8")
if not data.endswith(b"\n") or b"\n" in data[:-1] or b"\r" in data or len(data) < 2:
    sys.exit("password file must be one non-empty line ending in a newline")
sys.stdout.buffer.write(data)
' "$1"
}

# Refuse a bad password file before anything is created or started; the
# pipe below checks the opened file again.
read_password "$PWFILE" > /dev/null || fail "password file refused"

TMP="$(mktemp ./.prismind-dump.XXXXXX)"
DONE=0
cleanup() { if [ "$DONE" != 1 ]; then rm -f -- "$TMP"; fi; }
trap cleanup EXIT

# shellcheck disable=SC2016  # expanded inside the container, on purpose
read_password "$PWFILE" | docker exec -i "$CONTAINER" sh -c \
  'IFS= read -r PGPASSWORD && export PGPASSWORD && exec pg_dump -h 127.0.0.1 -U "$1" -d "$2" -Fc' \
  sh "$DBUSER" "$DB" > "$TMP" \
  || fail "pg_dump failed (or the password file was refused); no backup written"
[ -s "$TMP" ] || fail "pg_dump produced an empty file; no backup written"

FINAL="prismind-$(date +%Y%m%d-%H%M%S).dump"
# -T: never move into an existing directory of that name; -n: never overwrite.
mv -nT -- "$TMP" "$FINAL"
[ -e "$TMP" ] && fail "refusing to overwrite an existing backup: $DIR/$FINAL"
DONE=1
echo "backup_pg: wrote $DIR/$FINAL ($(stat -c %s "$FINAL") bytes)"
