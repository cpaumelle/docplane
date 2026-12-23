"""Browser-test tooling (#52) stays a dev/CI-only package and never reaches the runtime image."""
import json
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1]


def test_dashboard_image_context_excludes_the_browser_test_package():
    ignored = (DASHBOARD / ".dockerignore").read_text().split()
    assert "browser-tests" in ignored, "the dashboard image does COPY . ./dashboard; the browser tests must be excluded"


def test_browser_dependencies_are_not_dashboard_dependencies():
    manifest = json.loads((DASHBOARD / "package.json").read_text())
    declared = {**manifest.get("dependencies", {}), **manifest.get("devDependencies", {})}
    assert not [name for name in declared if "playwright" in name or "puppeteer" in name]
    assert not [line for line in (DASHBOARD / "requirements.txt").read_text().splitlines() if "playwright" in line.lower()]


def test_browser_package_is_private_and_pins_playwright_exactly():
    package = json.loads((DASHBOARD / "browser-tests" / "package.json").read_text())
    assert package["private"] is True
    version = package["devDependencies"]["@playwright/test"]
    assert version[0].isdigit(), "pin an exact version so the CI browser build is reproducible"
    assert (DASHBOARD / "browser-tests" / "package-lock.json").is_file()
