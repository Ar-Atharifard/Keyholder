from pathlib import Path
from sqlite3 import connect

from sqlalchemy import Engine, create_engine, event, make_url, text
from sqlalchemy.orm import Session, sessionmaker


def make_database(url: str, *, busy_timeout: float = 5) -> tuple[Engine, sessionmaker[Session]]:
    url_config = make_url(url)
    sqlite = url_config.get_backend_name() == "sqlite"
    if not sqlite:
        if url_config.drivername == "postgresql":
            url_config = url_config.set(drivername="postgresql+psycopg")
        elif url_config.drivername != "postgresql+psycopg":
            raise ValueError("Use SQLite or PostgreSQL with psycopg")
    engine = create_engine(
        url_config,
        connect_args=(
            {"check_same_thread": False, "timeout": busy_timeout}
            if sqlite
            else {"connect_timeout": 5, "options": "-c timezone=UTC -c lock_timeout=5s"}
        ),
        pool_pre_ping=True,
        hide_parameters=True,
    )
    if sqlite:

        @event.listens_for(engine, "connect")
        def configure(connection: object, _: object) -> None:
            # DBAPI is intentionally isolated from persistence callers.
            cursor = connection.cursor()  # type: ignore[attr-defined]
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine, sessionmaker(engine, expire_on_commit=False)


def begin_business_write(db: Session) -> None:
    """Serialize short ledger and storage changes that share business invariants."""
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    else:
        db.execute(text("SELECT pg_advisory_xact_lock(1262836040, 1)"))


def read_sqlite(path: Path) -> Engine:
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    return create_engine("sqlite://", creator=lambda: connect(uri, uri=True), hide_parameters=True)
