"""Malformed password-file contents shared by the backend reader
(tests/test_postgres_backend.py::TestPasswordFile::test_bad_format_is_refused)
and the backup script's reader
(tests/test_backup_pg_script.py::test_malformed_password_file_is_refused),
so the two readers stay held to one contract. Test-only: the backup script
itself stays standalone."""

MALFORMED_PASSWORD_FILES = {
    "no-newline": b"s3cret",
    "empty-line": b"\n",
    "empty": b"",
    "two-lines": b"a\nb\n",
    "crlf": b"s3cret\r\n",
    "not-utf8": b"\xff\n",
    "second-line-after-64k": b"a" * 65535 + b"\nsecond-line\n",
}
