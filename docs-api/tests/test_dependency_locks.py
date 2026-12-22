"""The API and MCP images must install exactly the accepted production dependency baseline.

A rebuild once resolved newer transitive packages than the running image (pymdown-extensions 13.1.2 to 14.0.1
and twelve others) because only direct dependencies were declared. Each service now has a requirements file
(its direct dependencies) and a constraints file (the exact accepted installed set), and its Docker build both
installs with the constraints and fails if the installed set differs from them.

These offline checks keep that contract from eroding. They do not resolve anything, so they cannot drift with
the package index. The dependency-lock workflow installs the locks on each service's own Python and compares
the real installed sets.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]
SERVICES = {
    "docs-api": {"dir": ROOT / "docs-api", "dockerfile": ROOT / "docs-api" / "Dockerfile"},
    "docs-mcp": {"dir": ROOT / "mcp", "dockerfile": ROOT / "mcp" / "Dockerfile"},
}
BASE_TOOLING = {"pip", "setuptools", "wheel"}
EXACT = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9._+!-]+)")


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def lines(path: Path):
    for raw in path.read_text().splitlines():
        text = raw.strip()
        if text and not text.startswith("#"):
            yield text


def lock(service: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    for text in lines(SERVICES[service]["dir"] / "constraints.txt"):
        match = EXACT.fullmatch(text)
        assert match, f"{service}: constraint is not an exact name==version pin: {text!r}"
        name = normalise(match.group(1))
        assert name not in pins, f"{service}: duplicate constraint for {name}"
        pins[name] = match.group(2)
    return pins


@pytest.mark.parametrize("service", SERVICES)
def test_constraints_are_exact_unique_and_exclude_base_tooling(service):
    pins = lock(service)
    assert pins, f"{service}: empty lock"
    assert not BASE_TOOLING & set(pins), f"{service}: base-image tooling must not be locked here"


@pytest.mark.parametrize("service", SERVICES)
def test_every_direct_requirement_is_locked_to_a_version_it_allows(service):
    pins = lock(service)
    for text in lines(SERVICES[service]["dir"] / "requirements.txt"):
        requirement = Requirement(text)
        name = normalise(requirement.name)
        assert name in pins, f"{service}: direct dependency {name} has no constraint"
        assert requirement.specifier.contains(Version(pins[name]), prereleases=True), (
            f"{service}: lock pins {name}=={pins[name]}, outside the declared range {requirement.specifier}")


@pytest.mark.parametrize("service", SERVICES)
def test_the_docker_build_installs_with_the_constraints_and_verifies_the_result(service):
    dockerfile = SERVICES[service]["dockerfile"].read_text()
    assert re.search(r"pip install[^\n]*-r requirements\.txt -c constraints\.txt", dockerfile), "install must apply the constraints"
    assert re.search(r"COPY [^\n]*constraints\.txt", dockerfile), "the constraints file must be copied into the build"
    assert "diff -u" in dockerfile and "installed.lock" in dockerfile, "the build must fail when the installed set differs from the lock"
    # no unconstrained installation of the service's dependencies anywhere in the build
    for command in re.findall(r"pip install[^\n&]*", dockerfile):
        assert "-c constraints.txt" in command, f"unconstrained install: {command!r}"


def test_the_production_baseline_pins_that_caused_the_incident_are_held():
    # pymdown-extensions drives the rendered site (details, superfences/mermaid, tabbed). Changing it is a
    # deliberate dependency update with a rendering check, never a side effect of a rebuild.
    assert lock("docs-api")["pymdown-extensions"] == "13.1.2"
    assert lock("docs-api")["mkdocs-material"] == "9.7.3"
    assert lock("docs-mcp")["mcp"] == "1.29.0"
