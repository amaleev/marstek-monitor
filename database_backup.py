"""Stream a verified SQLite snapshot to stdout, or restore one from stdin."""

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path


def open_readonly(database, *, sealed=False):
    options = "?mode=ro&immutable=1" if sealed else "?mode=ro"
    return sqlite3.connect(database.absolute().as_uri() + options, uri=True)


def copy_database(source, destination, *, restore=False):
    with closing(open_readonly(source, sealed=restore)) as origin, closing(sqlite3.connect(destination)) as target:
        origin.backup(target)
        if not restore:
            target.execute("PRAGMA journal_mode=DELETE")


def validate_database(database):
    with closing(open_readonly(database, sealed=True)) as connection:
        if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("Проверка целостности SQLite не пройдена.")
        required = {"id", "method", "timestamp", "payload", "error"}
        columns = {row[1] for row in connection.execute("PRAGMA table_info(samples)")}
        if not required.issubset(columns):
            raise ValueError("В файле отсутствует таблица телеметрии Marstek Monitor.")


def remove_web_sessions(snapshot):
    with closing(sqlite3.connect(snapshot)) as connection, connection:
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'auth_sessions'"
        ).fetchone():
            connection.execute("DELETE FROM auth_sessions")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("backup", "restore"))
    command = parser.parse_args().command
    database = Path(os.environ.get("MARSTEK_DB", "data/telemetry.sqlite3"))
    try:
        # Keep the temporary file on disk even when the container uses a RAM-backed /tmp.
        with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=database.parent) as directory:
            staged = Path(directory) / "snapshot.sqlite3"
            if command == "backup":
                copy_database(database, staged)
                remove_web_sessions(staged)
                validate_database(staged)
                with staged.open("rb") as export:
                    shutil.copyfileobj(export, sys.stdout.buffer)
            else:
                with staged.open("wb") as incoming:
                    shutil.copyfileobj(sys.stdin.buffer, incoming)
                validate_database(staged)
                remove_web_sessions(staged)
                copy_database(staged, database, restore=True)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Ошибка обработки копии SQLite. {error}\n")


if __name__ == "__main__":
    main()
