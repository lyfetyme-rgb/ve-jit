"""Static checks for the hosted staging deployment (Render + Vercel).

These tests do not contact Render or Vercel. They guard the packaging fixes
that make the production image runnable: the API image must include the
isolated skills, retailer catalog, static UIs, and the PostgreSQL driver.
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _render_config():
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((ROOT / "render.yaml").read_text(encoding="utf-8"))


def test_render_blueprint_provisions_api_postgres_and_key_value():
    config = _render_config()
    services = {service["name"]: service for service in config["services"]}
    databases = {database["name"]: database for database in config["databases"]}

    api = services["vejit-staging-api"]
    assert api["type"] == "web"
    assert api["runtime"] == "docker"
    assert api["dockerfilePath"] == "./backend/Dockerfile"
    assert api["dockerContext"] == "."
    assert api["healthCheckPath"] == "/health/ready"
    assert "vejit-staging-kv" in services
    assert "vejit-staging-db" in databases

    env = {item["key"]: item for item in api["envVars"]}
    assert env["DATABASE_URL"]["fromDatabase"]["name"] == "vejit-staging-db"
    assert env["REDIS_URL"]["fromService"]["name"] == "vejit-staging-kv"
    assert env["SECRET_KEY"]["generateValue"] is True
    assert env["LOCAL_USERS_JSON"]["sync"] is False
    assert env["ALLOWED_ORIGINS"]["sync"] is False
    assert env["RETAILER_CONFIG"]["value"] == "/app/config/retailers.demo.json"


def test_backend_image_ships_runtime_assets_and_postgres_driver():
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    for needle in (
        "requirements-postgres.txt",
        "COPY backend/app/",
        "COPY skills/",
        "COPY config/",
        "COPY frontend/",
        "EDGE_SKILLS_ROOT=/app/skills",
        "RETAILER_CONFIG=/app/config/retailers.demo.json",
        "${PORT:-8000}",
    ):
        assert needle in dockerfile, f"backend/Dockerfile must contain {needle!r}"


def test_dockerignore_keeps_local_state_and_secrets_out_of_the_image():
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    for needle in (
        ".git",
        "node_modules",
        "**/*.db",
        "audit_logs",
        "releases",
        ".env",
        "backend/.venv",
    ):
        assert needle in ignore, f".dockerignore must exclude {needle!r}"


def test_compose_builds_from_repo_root_and_persists_data_directory():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "context: ." in compose
    assert "dockerfile: backend/Dockerfile" in compose
    assert "sqlite:////app/data/vejit.db" in compose
    assert "AUDIT_LOG_PATH=/app/data/audit_logs/audit.log" in compose
    assert "vejit_data:/app/data" in compose
    assert "sqlite:///./vejit.db" not in compose


def test_managed_postgres_url_is_pinned_to_the_shipped_driver():
    from app.db.database import normalize_database_url

    assert normalize_database_url("postgresql://u:p@db:5432/vejit") == (
        "postgresql+psycopg2://u:p@db:5432/vejit"
    )
    assert normalize_database_url("postgres://u:p@db:5432/vejit") == (
        "postgresql+psycopg2://u:p@db:5432/vejit"
    )
    assert normalize_database_url("postgresql+psycopg2://u:p@db/vejit") == (
        "postgresql+psycopg2://u:p@db/vejit"
    )
    assert normalize_database_url("sqlite:///./vejit.db") == "sqlite:///./vejit.db"
