#!/bin/bash
# Snapshot of prismind's local state -- the files that are not in git and
# not reproducible from it.
#
# What is here, and how bad losing each one would be:
#
#   config.toml                  the host's actual configuration. Not in
#                                git (gitignored), so a loss means
#                                reconstructing it from memory.
#   credentials.json             Google OAuth client secret. Recoverable
#                                from the Cloud console, but only by
#                                someone who knows which project.
#   token.json                   the refresh token. Recoverable only by
#                                re-running scripts/init_google_auth.py
#                                interactively, which needs a human and a
#                                browser -- so losing it takes the
#                                service down until someone is available.
#   .prismind_projects.json      project registry.
#   .prismind_memory_cache.json  the canonical store of identities and
#                                session records when memory runs in file
#                                mode. Not a cache any more, despite the
#                                name, and not rebuildable from anything.
#
# All five are required. A missing item, a symlink whose target is gone,
# an item that is not a regular file, or an empty one fails the backup
# (exit 1) instead of producing a partial archive -- a backup that is
# reported as ok while holding none of the files' contents is the failure
# this script exists to prevent. The checks are structural (each item
# present, a regular file, not empty); they do not prove the contents are
# valid or that the refresh token still works.
#
# On a production slot each of these is a symlink into ../shared/, so the
# archive is made with tar -h: it stores what the links point at, not the
# links. After writing it, the script reads the archive's listing back and
# fails -- removing its own temporary archive, so nothing is published --
# unless every item is in it exactly once, as a regular file of non-zero
# size. Nothing is extracted to disk for this,
# so no extra copy of the credentials is made.
#
# The deploy runner runs this before it touches anything. A deploy itself
# does not write any of these files -- they are gitignored, so pinning
# leaves them alone, and on a production slot they are symlinks into
# ../shared/ -- but the running service does write to the memory store,
# and "the deploy did not break it" is a weaker statement than "we have a
# copy".
#
# Usage:
#   ./scripts/backup.sh
#   BACKUP_DIR=/path/to/dest ./scripts/backup.sh
#
# Env (optional overrides):
#   BACKUP_DIR      (default: <repo>/backups)
#   RETENTION_DAYS  (default: 30)
set -euo pipefail

# Overridable so the script can be exercised against a tree other than the
# one it lives in; defaults to its own repo, which is what the deploy
# runner wants.
REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BACKUP_DIR="${BACKUP_DIR:-$REPO_DIR/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"

ITEMS=(
    config.toml
    credentials.json
    token.json
    .prismind_projects.json
    .prismind_memory_cache.json
)

fail() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) backup FAILED: $*" >&2
    exit 1
}

for item in "${ITEMS[@]}"; do
    path="$REPO_DIR/$item"
    # -e follows symlinks, so a dangling link reads as missing.
    [[ -e "$path" ]] || fail "$item missing"
    # -h below would recurse into a directory; refuse anything not a file.
    [[ -f "$path" ]] || fail "$item not a regular file"
    [[ -s "$path" ]] || fail "$item empty"
done

# 700 before anything lands in it: two of these files are credentials,
# and a world-readable directory would be a worse problem than the one
# this script solves.
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

TS=$(date -u +%Y%m%dT%H%M%SZ)

# Write and verify under a name only this run owns, then publish it. Two
# runs in the same second would otherwise share one path, and a failing
# run's cleanup would delete the other run's good archive. The temporary
# name starts with a dot and ends in .tmp, so the retention find below
# never matches it; the EXIT trap removes it on every way out
# (tests/test_backup_script.py::test_failed_run_keeps_an_earlier_archive,
# ::test_runs_in_one_second_publish_distinct_archives).
# mktemp creates it 0600; umask 077 keeps tar from widening that.
TMP=$(mktemp "$BACKUP_DIR/.prismind-state-${TS}-XXXXXX.tmp")
trap 'rm -f -- "$TMP"' EXIT
SUFFIX=${TMP##*-}
SUFFIX=${SUFFIX%.tmp}
OUT="$BACKUP_DIR/prismind-state-${TS}-${SUFFIX}.tar.gz"

# -h: store the files the symlinks point at, not the links.
if ! (umask 077 && tar -czhf "$TMP" -C "$REPO_DIR" "${ITEMS[@]}"); then
    fail "tar could not write $TMP"
fi
chmod 600 "$TMP"

# Verify what was written, not what was asked for. The listing format is
# pinned (C locale, numeric owner; GNU tar) so the fields are: mode
# owner/group size date time name (a symlink adds "-> target" after the
# name). This is a structural check -- each item is in the archive once,
# as a regular file with bytes in it. It does not parse the JSON or test
# that the token still works.
if ! listing=$(LC_ALL=C tar -tvzf "$TMP" --numeric-owner); then
    fail "could not list $TMP"
fi
for item in "${ITEMS[@]}"; do
    lines=$(printf '%s\n' "$listing" | awk -v n="$item" '$6 == n')
    count=$(printf '%s' "$lines" | grep -c '' || true)
    [[ "$count" -eq 1 ]] || fail "$item appears $count times in archive"
    read -r mode _ size _ <<<"$lines"
    [[ "${mode:0:1}" == "-" ]] || fail "$item not a regular file in archive (mode $mode)"
    [[ "$size" =~ ^[0-9]+$ && "$size" -gt 0 ]] || fail "$item empty in archive (size $size)"
done

# ln -T, not mv: it refuses an existing destination instead of replacing
# it, and -T stops a directory (or a link to one) at $OUT from receiving
# the link inside it (tests/test_backup_script.py::
# test_publish_refuses_a_directory_at_the_destination).
ln -T -- "$TMP" "$OUT" || fail "could not publish $OUT"
rm -f -- "$TMP"

find "$BACKUP_DIR" -maxdepth 1 -name 'prismind-state-*.tar.gz' -mtime +"$RETENTION_DAYS" -delete

echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) backup ok: $OUT ($(stat -c%s "$OUT") bytes, ${#ITEMS[@]} items)"
