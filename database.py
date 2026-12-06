"""SQLite connections, versioned upgrades and recovery snapshots."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


VERSION = 1
ROOT = Path(__file__).resolve().parent


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


@contextmanager
def write(db):
    """Acquire the write reservation before checking mutable state."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield db


def backup(path, destination):
    source_path = Path(path).resolve(strict=True)
    with Path(destination).open("xb"):
        pass
    try:
        with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(destination)) as target:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup did not pass SQLite integrity check.")
    except BaseException:
        Path(destination).unlink(missing_ok=True)
        raise


def sql_file(db, filename):
    statement = ""
    for line in (ROOT / filename).read_text(encoding="utf-8").splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    if statement.strip():
        raise RuntimeError(f"Incomplete SQL in {filename}")


def initialize(path, seed):
    existed = Path(path).is_file()
    db = connect(path)
    try:
        db.execute("PRAGMA journal_mode = WAL")
        with write(db):
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise RuntimeError("Database schema is newer than this application.")
            if version == VERSION:
                return
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if existed and tables:
                destination = Path(str(path) + ".pre-timepulse.sqlite3")
                if not destination.exists():
                    backup(path, destination)
            sql_file(db, "schema.sql")
            for table, columns in {
                "users": {"access_hash": "TEXT", "auth_version": "INTEGER NOT NULL DEFAULT 0",
                          "archived": "INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0,1))"},
                "subjects": {"course": "TEXT", "target": "INTEGER NOT NULL DEFAULT 75 CHECK (target BETWEEN 1 AND 100)",
                             "archived": "INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0,1))"},
                "sessions": {"lat": "REAL", "lon": "REAL", "loc_accuracy": "REAL",
                             "cancel_reason": "TEXT", "closed_at": "TEXT"},
                "attendance": {"distance_m": "REAL"},
                "audit_log": {"before_status": "TEXT", "after_status": "TEXT", "reason": "TEXT"},
            }.items():
                existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            sql_file(db, "migration_001.sql")
            if not db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                seed(db)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Existing database has foreign key violations. Repair it before upgrading.")
            db.execute(f"PRAGMA user_version = {VERSION}")
    finally:
        db.close()
