"""Migration runner smoke tests."""

import os
import subprocess
import sys
import tempfile
import uuid

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MIGRATE = os.path.join(REPO, "infrastructure", "migrations", "migrate.py")


def fresh_db(tmp_path):
    """Create a database with all application tables via the ORM, then migrate."""
    import os

    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path / 'edge.db'}"
    from sqlalchemy import create_engine

    from app.db.database import Base
    import app.business.models  # noqa: F401
    import app.cloud.models  # noqa: F401
    import app.console.models  # noqa: F401
    import app.edge.models  # noqa: F401
    import app.integrations.models  # noqa: F401
    import app.planes.models  # noqa: F401

    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    engine.dispose()
    os.environ.pop("DATABASE_URL", None)
    return str(tmp_path / "edge.db")


def run(db, *args):
    return subprocess.run([sys.executable, MIGRATE, "--db", db, *args], capture_output=True, text=True, timeout=30)


def test_migrate_then_status_then_migrate_again_is_noop(tmp_path):
    db = fresh_db(tmp_path)
    first = run(db)
    assert first.returncode == 0, first.stderr
    assert "applied" in first.stdout

    status = run(db, "--status")
    assert status.returncode == 0
    assert "applied" in status.stdout
    assert "pending" not in status.stdout

    second = run(db)
    assert second.returncode == 0
    assert "nothing to apply" in second.stdout


def test_append_only_trigger_rejects_update(tmp_path):
    db = fresh_db(tmp_path)
    result = run(db)
    assert result.returncode == 0

    import sqlite3

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO inventory_ledger(sku, store_id, delta, reason, actor) VALUES ('DAIRY-001', 'store_001', -1, 'SALE', 'test')")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE inventory_ledger SET sku = 'X'")
    conn.close()


def test_baseline_marks_migrations_applied(tmp_path):
    db = fresh_db(tmp_path)
    result = run(db, "--baseline")
    assert result.returncode == 0
    status = run(db, "--status")
    assert "pending" not in status.stdout


def test_business_control_plane_migration_is_recorded_and_idempotent(tmp_path):
    db = fresh_db(tmp_path)
    result = run(db)
    assert result.returncode == 0, result.stderr
    status = run(db, "--status")
    assert "0004  applied  0004_business_control_plane.sqlite.sql" in status.stdout

    import sqlite3
    from pathlib import Path

    migration = (
        Path(REPO) / "infrastructure" / "migrations" / "0004_business_control_plane.sqlite.sql"
    ).read_text(encoding="utf-8")
    conn = sqlite3.connect(db)
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {
        "business_leads",
        "business_subscriptions",
        "business_billing_events",
        "business_users",
        "business_user_invites",
        "business_password_resets",
        "business_email_outbox",
    } <= tables
    # Re-running the SQL directly must be safe (IF NOT EXISTS everywhere).
    conn.executescript(migration)
    conn.execute(
        "INSERT INTO business_users (tenant_id, email, name, role, status)"
        " VALUES ('t1', 'a@example.test', 'A', 'operator', 'INVITED')"
    )
    conn.commit()
    conn.close()
