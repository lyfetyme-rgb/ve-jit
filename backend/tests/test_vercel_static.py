"""Vercel static-dashboard wiring checks (no network, no Vercel CLI needed)."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"


def test_vercel_project_targets_frontend_only():
    config = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert config["outputDirectory"] == "frontend"
    assert config["framework"] is None
    assert config["cleanUrls"] is True


def test_config_loaded_before_app():
    html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert html.index("config.js") < html.index("app.js")
    assert html.index("auth.js") < html.index("app.js")


def test_api_base_is_injected_without_touching_call_sites():
    config = (FRONTEND / "config.js").read_text(encoding="utf-8")
    assert "window.VEJIT_API_BASE" in config
    app = (FRONTEND / "app.js").read_text(encoding="utf-8")
    assert "function apiUrl(path)" in app
    assert "fetch(apiUrl(url), opts)" in app
    assert 'window.VEJIT_API_BASE = ""' not in app  # only config.js owns the default
    assert app.count('fetchJson("/api/v1/') >= 10


def test_console_ui_also_has_own_config():
    config = (FRONTEND / "console" / "config.js").read_text(encoding="utf-8")
    assert "window.VEJIT_API_BASE" in config
    app = (FRONTEND / "console" / "app.js").read_text(encoding="utf-8")
    assert "function api(path)" in app


def test_authenticated_panels_load_after_sign_in():
    """BENGAL/PCI/DLQ must run inside boot(), after the token exists."""
    app = (FRONTEND / "app.js").read_text(encoding="utf-8")
    assert "loadPci().catch" not in app
    assert "loadBengal().catch" not in app
    boot_start = app.index("async function boot()")
    boot_end = app.index("boot().catch", boot_start)
    boot_body = app[boot_start:boot_end]
    for call in ("loadPci()", "loadBengal()", "loadDlqBanner()"):
        assert call in boot_body, f"{call} must run from boot() after sign-in"


def test_no_secrets_in_static_bundle():
    for path in FRONTEND.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for forbidden in ("api_token=", "cloud_signer_token", "policy_signing_key=", "password="):
                assert forbidden not in text, f"{path.name} must not contain secrets"


def test_vercel_build_injects_public_api_origin():
    config = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert config["buildCommand"] == "node scripts/vercel-inject-config.mjs"
    script = (ROOT / "scripts" / "vercel-inject-config.mjs").read_text(encoding="utf-8")
    assert "VEJIT_API_BASE" in script
    assert "frontend/config.js" in script
    assert "frontend/console/config.js" in script
    assert "secrets" in script.lower()
