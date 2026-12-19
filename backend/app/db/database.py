from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base
from app.config import settings


def normalize_database_url(url: str) -> str:
    """Pin managed PostgreSQL URLs to the driver shipped in production.

    SQLAlchemy 2.1 defaults ``postgresql://`` to psycopg 3, while the platform
    ships ``psycopg2-binary`` (see requirements-postgres.txt). Render supplies a
    plain ``postgresql://`` URL, so make the driver explicit instead of
    depending on the SQLAlchemy version's default DBAPI.
    """
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


database_url = normalize_database_url(settings.DATABASE_URL)
connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
engine = create_engine(database_url, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def ensure_version_columns() -> None:
    """Add post-release columns to an existing database.

    Idempotent and safe on PostgreSQL: the previous SELECT-then-ALTER probe
    could abort the surrounding transaction when a column was missing. The
    inspector reads the catalog first, so ALTER runs only for real gaps.
    """
    from sqlalchemy import inspect, text

    with engine.begin() as conn:
        inspector = inspect(conn)
        known: dict[str, set[str]] = {}

        def columns(table: str) -> set[str]:
            if table not in known:
                known[table] = (
                    {column["name"] for column in inspector.get_columns(table)}
                    if inspector.has_table(table)
                    else set()
                )
            return known[table]

        def add(table: str, column: str, ddl: str) -> None:
            if not inspector.has_table(table):
                return
            if column in columns(table):
                return
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))
            known[table].add(column)

        for table in (
            "inventory_items",
            "purchase_orders",
            "transfer_orders",
            "commerce_orders",
            "loyalty_members",
            "recommendations",
        ):
            add(table, "version", "version INTEGER NOT NULL DEFAULT 1")

        # Multi-tenant scoping added for the Store Console; nullable for older rows.
        add("recommendations", "tenant_id", "tenant_id TEXT")
        add("recommendations", "store_id", "store_id TEXT")

        # SKU namespace for config-loaded retailers (new console tenant column).
        add("console_tenants", "sku_prefix", "sku_prefix TEXT")

        # Priority lane added to the Atlassian outbox after the first release.
        add("int_atlassian_outbox", "priority", "priority INTEGER NOT NULL DEFAULT 3")

        # Freshness: category lets shelf-life rules target a product class
        # without a rule per SKU. Nullable so existing catalogs keep working.
        add("inventory_items", "category", "category VARCHAR(64)")

        # Waste logging grew from a single row into a lot-linked audit record.
        # Additive columns only; old rows remain valid with NULLs/defaults.
        for column, ddl in (
            ("disposition", "disposition VARCHAR(32) NOT NULL DEFAULT 'DISCARDED'"),
            ("lot_id", "lot_id INTEGER"),
            ("lot_code", "lot_code VARCHAR(128)"),
            ("expiration_date", "expiration_date DATE"),
            ("notes", "notes TEXT"),
            ("event_id", "event_id VARCHAR(64)"),
        ):
            add("waste_records", column, ddl)


def get_db():
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
