"""PostgreSQL endpoint selection shared by both schema-catalogue host wrappers.

A source container may sit on several Docker networks (hub2's charliehub-postgres is on
charliehub-net-data and the HBA-scoped charliehub-net-kerlink-register). The wrappers then
select the address on CATALOGUE_SOURCE_DOCKER_NETWORK and nothing else; without that setting
they keep the original rule (exactly one addressed network). Every ambiguity fails closed
with exit 78 before the Python entrypoint runs. Pure tests against a fake `docker`.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"

WRAPPERS = [
    ("run_schema_catalogue_reconciliation.sh", "DOCPLANE_SCHEMA_CATALOGUE_ENV_FILE",
     "DOCPLANE_SCHEMA_CATALOGUE_TOKEN", "schema_catalogue.py"),
    ("run_schema_catalogue_source_observer.sh", "DOCPLANE_SCHEMA_OBSERVER_ENV_FILE",
     "DOCPLANE_SCHEMA_OBSERVER_TOKEN", "schema_catalogue_observer.py"),
]
WRAPPER_IDS = ["generator", "observer"]

DATA = "charliehub-net-data=172.27.0.4"
KERLINK = "charliehub-net-kerlink-register=172.24.0.2"


def _run(tmp_path, wrapper, *, inspect_rows, network=None, plaintext=None):
    """Run one wrapper (--dry-run) against a fake docker; return (result, receipt or None)."""
    wrapper_name, env_file_var, token_var, entrypoint = wrapper
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    for name in (wrapper_name, "secret_source.py", "schema_catalogue_connection.py",
                 "schema_catalogue_endpoint.sh"):
        (scripts / name).write_text((SCRIPTS / name).read_text(encoding="utf-8"), encoding="utf-8")
    receipt = tmp_path / "receipt.json"
    (scripts / entrypoint).write_text(
        "import json, os, sys\n"
        "sys.path.insert(0, os.path.dirname(__file__))\n"
        "from schema_catalogue_connection import source_connection_parameters\n"
        "params = source_connection_parameters()\n"
        "open(os.environ['WRAPPER_RECEIPT'], 'w').write(json.dumps({'host': params['host'], "
        "'sslmode': params.get('sslmode'), "
        "'verified': os.environ.get('CATALOGUE_SOURCE_DOCKER_NETWORK_VERIFIED')}))\n",
        encoding="utf-8",
    )
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    for name in ("db-password", "docplane-token"):
        (secrets / name).write_text("synthetic", encoding="utf-8")
        (secrets / name).chmod(0o400)
    settings = [
        "DOCPLANE_API=https://docplane.invalid",
        f"{token_var}_FILE={secrets / 'docplane-token'}",
        "CATALOGUE_DB_KEY=charliehub_domains",
        "CATALOGUE_DB_DISPLAY='CharlieHub control-plane PostgreSQL'",
        "CATALOGUE_SCHEMAS=ccm,transit",
        "CATALOGUE_SOURCE_DB=charliehub_domains",
        "CATALOGUE_SOURCE_USER=docplane_catalogue_reader",
        f"CATALOGUE_SOURCE_PASSWORD_FILE={secrets / 'db-password'}",
        "CATALOGUE_SOURCE_PORT=5432",
        "CATALOGUE_SOURCE_COMPOSE_PROJECT=charliehub",
        "CATALOGUE_SOURCE_COMPOSE_SERVICE=charliehub-postgres",
    ]
    if network is not None:
        settings.append(f"CATALOGUE_SOURCE_DOCKER_NETWORK={network}")
    if plaintext is not None:
        environment, identity = plaintext
        settings += [f"CATALOGUE_ENVIRONMENT={environment}", f"CATALOGUE_SOURCE_IDENTITY={identity}",
                     "CATALOGUE_SOURCE_SSLMODE=disable"]
    env_file = tmp_path / "settings.env"
    env_file.write_text("\n".join(settings) + "\n", encoding="utf-8")
    env_file.chmod(0o600)
    rows = tmp_path / "inspect-rows"
    rows.write_text("".join(f"{row}\n" for row in inspect_rows), encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ $1 == ps ]]; then printf 'postgres-container\\n'; "
        f"elif [[ $1 == inspect ]]; then cat {rows}; else exit 2; fi\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    env = os.environ.copy()
    env.pop("CATALOGUE_SOURCE_DOCKER_NETWORK", None)
    env.update({
        "PATH": f"{fake_bin}:{env['PATH']}",
        env_file_var: str(env_file),
        "DOCPLANE_SCHEMA_CATALOGUE_LOCK_FILE": str(tmp_path / "lock"),
        "DOCPLANE_SCHEMA_CATALOGUE_METRICS_FILE": str(tmp_path / "absent" / "x.prom"),
        "WRAPPER_RECEIPT": str(receipt),
    })
    result = subprocess.run(["bash", str(scripts / wrapper_name), "--dry-run"],
                            env=env, capture_output=True, text=True)
    return result, (json.loads(receipt.read_text()) if receipt.exists() else None)


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
def test_single_network_container_keeps_the_original_rule(tmp_path, wrapper):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=[DATA])
    assert result.returncode == 0, result.stderr
    assert receipt["host"] == "172.27.0.4"


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
def test_single_network_container_with_the_network_configured(tmp_path, wrapper):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=[DATA], network="charliehub-net-data")
    assert result.returncode == 0, result.stderr
    assert receipt["host"] == "172.27.0.4"


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
def test_multi_network_container_without_configuration_fails_closed(tmp_path, wrapper):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=[DATA, KERLINK])
    assert result.returncode == 78
    assert "endpoint did not resolve uniquely" in result.stderr
    assert "CATALOGUE_SOURCE_DOCKER_NETWORK" in result.stderr
    assert receipt is None


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
@pytest.mark.parametrize("rows", [[DATA, KERLINK], [KERLINK, DATA]], ids=["data-first", "data-last"])
def test_multi_network_container_selects_only_the_configured_network(tmp_path, wrapper, rows):
    # Docker's map enumeration order is not a contract: either order selects the same address.
    result, receipt = _run(tmp_path, wrapper, inspect_rows=rows, network="charliehub-net-data")
    assert result.returncode == 0, result.stderr
    assert receipt["host"] == "172.27.0.4"
    assert "172.24.0.2" not in result.stdout + result.stderr


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
@pytest.mark.parametrize("rows,network", [
    ([DATA, KERLINK], "charliehub-net-missing"),             # configured network not attached
    ([KERLINK, "charliehub-net-data="], "charliehub-net-data"),  # attached without an address
    ([DATA, "charliehub-net-data=172.27.0.9"], "charliehub-net-data"),  # duplicated: ambiguous
])
def test_configured_network_missing_unaddressed_or_ambiguous_fails_closed(tmp_path, wrapper, rows, network):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=rows, network=network)
    assert result.returncode == 78
    assert f"did not resolve uniquely on configured network {network}" in result.stderr
    assert receipt is None


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
def test_configured_network_with_an_invalid_address_fails_closed(tmp_path, wrapper):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=["charliehub-net-data=not-an-address", KERLINK],
                           network="charliehub-net-data")
    assert result.returncode == 78
    assert "endpoint validation failed" in result.stderr
    assert receipt is None


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
@pytest.mark.parametrize("network", ["bad/name", "-leading-dash", "net:x", ".hidden"])
def test_invalid_configured_network_name_is_refused(tmp_path, wrapper, network):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=[DATA], network=network)
    assert result.returncode == 78
    assert "not a valid Docker network name" in result.stderr
    assert receipt is None


# Trevarn plaintext bridges: unchanged allowlist, and the address actually used must be on it.
TREVARN = "trevarn-net=172.23.0.8"
OTHER = "trevarn-ops=172.30.0.8"


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
@pytest.mark.parametrize("plaintext", [("production", "VPS3/trevarn"), ("development", "VM1124/trevarn")])
def test_plaintext_bridge_still_allowed_on_its_single_network(tmp_path, wrapper, plaintext):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=[TREVARN], plaintext=plaintext)
    assert result.returncode == 0, result.stderr
    assert receipt == {"host": "172.23.0.8", "sslmode": "disable", "verified": "trevarn-net"}


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
@pytest.mark.parametrize("rows", [[TREVARN, OTHER], [OTHER, TREVARN]], ids=["bridge-first", "bridge-last"])
def test_plaintext_bridge_selected_explicitly_on_a_multi_network_container(tmp_path, wrapper, rows):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=rows, network="trevarn-net",
                           plaintext=("production", "VPS3/trevarn"))
    assert result.returncode == 0, result.stderr
    assert receipt == {"host": "172.23.0.8", "sslmode": "disable", "verified": "trevarn-net"}


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
def test_plaintext_refused_when_the_selected_address_is_off_the_bridge(tmp_path, wrapper):
    # Attached to trevarn-net, but configured to connect over another network: plaintext would
    # leave the allowlisted bridge, so it is refused even though the container is a member.
    result, receipt = _run(tmp_path, wrapper, inspect_rows=[TREVARN, OTHER], network="trevarn-ops",
                           plaintext=("production", "VPS3/trevarn"))
    assert result.returncode == 78
    assert "allowlisted Trevarn Docker bridge" in result.stderr
    assert receipt is None


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=WRAPPER_IDS)
@pytest.mark.parametrize("plaintext", [
    ("production", "VM1124/trevarn"),   # development identity labelled production
    ("staging", "VM1424/trevarn"),      # not allowlisted
    ("production", "hub2/charliehub-postgres"),
])
def test_plaintext_allowlist_is_unchanged_with_a_configured_network(tmp_path, wrapper, plaintext):
    result, receipt = _run(tmp_path, wrapper, inspect_rows=[TREVARN], network="trevarn-net",
                           plaintext=plaintext)
    assert result.returncode == 78
    assert "allowlisted Trevarn Docker bridge" in result.stderr
    assert receipt is None


def test_both_wrappers_share_one_resolution_and_never_take_an_arbitrary_address():
    library = (SCRIPTS / "schema_catalogue_endpoint.sh").read_text(encoding="utf-8")
    for name, *_ in WRAPPERS:
        wrapper = (SCRIPTS / name).read_text(encoding="utf-8")
        assert 'scripts/schema_catalogue_endpoint.sh"' in wrapper
        assert "schema_catalogue_select_endpoint" in wrapper
        assert ".NetworkSettings.Networks" not in wrapper      # no private copy of the selection
        assert "plaintext_bridge_network()" not in wrapper
        assert "com.docker.compose.project=" in wrapper         # container identity stays local
    assert "addresses[0]" not in library and "head -n" not in library
    assert "172." not in library
