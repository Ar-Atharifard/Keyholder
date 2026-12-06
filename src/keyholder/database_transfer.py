"""Copy a verified Keyholder SQLite snapshot to a freshly migrated PostgreSQL database."""

import argparse
import os
from collections.abc import Generator
from contextlib import closing
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, DateTime, Table, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError

from keyholder.db import make_database, read_sqlite
from keyholder.models import Base

REVISION = "0007"
BATCH_SIZE = 500
SEED_BACKEND = {"id": "marzban-default", "provider": "marzban", "config_ref": "default"}


def check_schema(db: Connection) -> None:
    schema = inspect(db)
    tables = set(schema.get_table_names())
    if tables != {*Base.metadata.tables, "alembic_version"}:
        raise ValueError("Expected a dedicated Keyholder database with the complete schema")
    if db.execute(text("SELECT version_num FROM alembic_version")).scalars().all() != [REVISION]:
        raise ValueError(f"Expected Alembic revision {REVISION} on both databases")
    for table in Base.metadata.sorted_tables:
        columns = {column["name"] for column in schema.get_columns(table.name)}
        if columns != set(table.columns.keys()):
            raise ValueError(f"Unexpected database columns in {table.name}")


def batches(db: Connection, table: Table, *, sqlite: bool) -> Generator[dict[str, Any]]:
    collation = "BINARY" if sqlite else "C"
    query = select(table).order_by(*(key.collate(collation) for key in table.primary_key))
    with db.execute(query.execution_options(yield_per=BATCH_SIZE)) as result:
        for rows in result.mappings().partitions(BATCH_SIZE):
            for source in rows:
                row = dict(source)
                for column in table.columns:
                    value = row[column.name]
                    if isinstance(column.type, DateTime) and isinstance(value, datetime):
                        row[column.name] = (
                            value.replace(tzinfo=UTC)
                            if value.tzinfo is None
                            else value.astimezone(UTC)
                        )
                yield row


def copy_snapshot(snapshot: Path, target_url: str) -> dict[str, int]:
    target, _ = make_database(target_url)
    source = read_sqlite(snapshot)
    try:
        if target.dialect.name != "postgresql":
            raise ValueError("Target must be PostgreSQL")
        with source.connect() as before, target.begin() as after:
            before.exec_driver_sql("BEGIN")
            check_schema(before)
            if before.exec_driver_sql("PRAGMA integrity_check").scalars().all() != ["ok"]:
                raise ValueError("SQLite snapshot did not pass integrity_check")
            if before.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                raise ValueError("SQLite snapshot contains invalid foreign keys")
            check_schema(after)
            preparer = after.dialect.identifier_preparer
            locks = ", ".join(
                preparer.quote(name) for name in (*sorted(Base.metadata.tables), "alembic_version")
            )
            after.exec_driver_sql(f"LOCK TABLE {locks} IN ACCESS EXCLUSIVE MODE")
            check_schema(after)
            tables = Base.metadata.sorted_tables
            for table in tables:
                existing = after.execute(select(table).limit(2)).mappings().all()
                if existing and not (
                    table.name == "backends" and [dict(row) for row in existing] == [SEED_BACKEND]
                ):
                    raise ValueError("Target already contains application data")
            after.execute(Base.metadata.tables["backends"].delete())
            counts: dict[str, int] = {}
            for table in tables:
                # Core inserts preserve database values without invoking ORM lifecycle logic.
                pending = []
                for row in batches(before, table, sqlite=True):
                    pending.append(row)
                    if len(pending) == BATCH_SIZE:
                        after.execute(table.insert(), pending)
                        pending.clear()
                if pending:
                    after.execute(table.insert(), pending)
                count = 0
                with closing(batches(before, table, sqlite=True)) as original:
                    with closing(batches(after, table, sqlite=False)) as copied:
                        for expected, actual in zip_longest(original, copied):
                            if expected != actual:
                                raise ValueError(f"Copied rows differ in {table.name}")
                            count += 1
                counts[table.name] = count
        return counts
    finally:
        source.dispose()
        target.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="path to a current SQLite backup")
    args = parser.parse_args()
    target = os.environ.get("KEYHOLDER_DATABASE_URL")
    if not target:
        parser.exit(1, "Set KEYHOLDER_DATABASE_URL to the empty PostgreSQL target.\n")
    try:
        counts = copy_snapshot(args.snapshot, target)
    except (OSError, ValueError, SQLAlchemyError):
        parser.exit(1, "Transfer failed. Verify the snapshot, schema revision and empty target.\n")
    for table, count in counts.items():
        print(f"{table}: {count}")


if __name__ == "__main__":
    main()
