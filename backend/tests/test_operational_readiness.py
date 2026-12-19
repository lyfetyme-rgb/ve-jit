"""Operational readiness guards: backlog tracking and public smoke monitoring.

These tests are static; they do not contact staging. They keep the operational
backlog and the scheduled smoke workflow from drifting out of the repository.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_smoke_workflow_covers_public_staging_endpoints():
    workflow = _read(".github/workflows/staging-smoke.yml")
    for needle in (
        "schedule",
        "workflow_dispatch",
        "https://vejit-staging-api.onrender.com/health",
        "https://vejit-staging-api.onrender.com/health/ready",
        "https://vejit-staging.vercel.app",
        "config.js",
    ):
        assert needle in workflow, f"staging-smoke.yml must contain {needle!r}"


def test_smoke_workflow_runs_on_a_schedule_with_timeout():
    workflow = _read(".github/workflows/staging-smoke.yml")
    assert "cron:" in workflow
    assert "timeout-minutes:" in workflow
    assert "permissions:" in workflow


def test_operational_readiness_tracks_priorities_and_evidence():
    doc = _read("docs/OPERATIONAL-READINESS.md")
    for marker in ("P0", "P1", "P2", "P3", "OPS-01", "OPS-03", "Acceptance"):
        assert marker in doc, f"OPERATIONAL-READINESS.md must contain {marker!r}"


def test_deploy_workflows_are_documented_in_readiness_backlog():
    doc = _read("docs/OPERATIONAL-READINESS.md")
    assert "deploy-staging.yml" in doc
    assert "deploy-staging-vercel.yml" in doc
    assert "staging-smoke.yml" in doc
