"""The schema-catalogue generator reports projection status like every other generated projection.

Pure tests: the --metrics-file contract of the generator (written on success and on failure,
never by --dry-run) and the wrapper's per-database file selection (skipped for --dry-run and
for hosts without the textfile directory).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import schema_catalogue  # noqa: E402

SCRIPTS = ROOT / "scripts"


def _series(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            out[name] = value
    return out


def test_metrics_written_on_success_name_the_database_artifact(monkeypatch, tmp_path):
    monkeypatch.setenv("CATALOGUE_DB_KEY", "trevarn")
    monkeypatch.setattr(schema_catalogue, "_reconcile", lambda args: 0)
    target = tmp_path / "docplane_schema_catalogue_trevarn.prom"
    assert schema_catalogue.main(["--metrics-file", str(target)]) == 0
    series = _series(target)
    assert series['docplane_generated_projection_drift{artifact="schema-catalogue-trevarn"}'] == "0"
    assert series['docplane_generated_projection_reconcile_success{artifact="schema-catalogue-trevarn"}'] == "1"
    assert 'docplane_generated_projection_last_run_unixtime{artifact="schema-catalogue-trevarn"}' in series


def test_metrics_written_as_failure_when_the_run_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("CATALOGUE_DB_KEY", "trevarn")

    def boom(args):
        raise RuntimeError("source unreachable")

    monkeypatch.setattr(schema_catalogue, "_reconcile", boom)
    target = tmp_path / "status.prom"
    with pytest.raises(RuntimeError, match="source unreachable"):
        schema_catalogue.main(["--metrics-file", str(target)])
    series = _series(target)
    assert series['docplane_generated_projection_reconcile_success{artifact="schema-catalogue-trevarn"}'] == "0"


def test_metrics_not_written_without_the_flag_and_refused_for_dry_run(monkeypatch, tmp_path):
    monkeypatch.setenv("CATALOGUE_DB_KEY", "trevarn")
    monkeypatch.setattr(schema_catalogue, "_reconcile", lambda args: 0)
    assert schema_catalogue.main([]) == 0
    assert not list(tmp_path.iterdir())
    with pytest.raises(SystemExit):
        schema_catalogue.main(["--dry-run", "--metrics-file", str(tmp_path / "x.prom")])


def _wrapper(tmp_path, *wrapper_args, metrics_env=None, make_dir=True):
    repository = tmp_path / "repo"
    scripts = repository / "scripts"
    scripts.mkdir(parents=True)
    wrapper = scripts / "run_schema_catalogue_reconciliation.sh"
    wrapper.write_text((SCRIPTS / wrapper.name).read_text(encoding="utf-8"), encoding="utf-8")
    wrapper.chmod(0o755)
    for module in ("secret_source.py", "schema_catalogue_connection.py", "schema_catalogue_endpoint.sh"):
        (scripts / module).write_text((SCRIPTS / module).read_text(encoding="utf-8"), encoding="utf-8")
    receipt = tmp_path / "receipt.json"
    (scripts / "schema_catalogue.py").write_text(
        "import json, os, sys\nopen(os.environ['WRAPPER_RECEIPT'], 'w').write(json.dumps({'args': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    for name in ("db-password", "docplane-token"):
        (secrets / name).write_text("synthetic", encoding="utf-8")
        (secrets / name).chmod(0o400)
    settings = tmp_path / "settings.env"
    settings.write_text(
        "DOCPLANE_API=https://docplane.invalid\n"
        f"DOCPLANE_SCHEMA_CATALOGUE_TOKEN_FILE={secrets / 'docplane-token'}\n"
        "CATALOGUE_DB_KEY=trevarn\nCATALOGUE_DB_DISPLAY='Trevarn PostgreSQL'\nCATALOGUE_SCHEMAS=platform\n"
        "CATALOGUE_SOURCE_DB=trevarn\nCATALOGUE_SOURCE_USER=trevarn_schema_catalogue_reader\n"
        f"CATALOGUE_SOURCE_PASSWORD_FILE={secrets / 'db-password'}\n"
        "CATALOGUE_SOURCE_PORT=5432\nCATALOGUE_SOURCE_COMPOSE_PROJECT=trevarn-core\n"
        "CATALOGUE_SOURCE_COMPOSE_SERVICE=postgres\nCATALOGUE_ENVIRONMENT=production\n"
        "CATALOGUE_SOURCE_IDENTITY=VPS3/trevarn\nCATALOGUE_SOURCE_SSLMODE=disable\n",
        encoding="utf-8",
    )
    settings.chmod(0o600)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text("#!/usr/bin/env bash\nif [[ $1 == ps ]]; then printf 'c\\n'; else printf 'trevarn-net=172.23.0.8\\n'; fi\n",
                      encoding="utf-8")
    docker.chmod(0o755)
    metrics_dir = tmp_path / "textfile"
    if make_dir:
        metrics_dir.mkdir()
    env = os.environ.copy()
    env.update({
        "PATH": f"{fake_bin}:{env['PATH']}",
        "DOCPLANE_SCHEMA_CATALOGUE_ENV_FILE": str(settings),
        "DOCPLANE_SCHEMA_CATALOGUE_LOCK_FILE": str(tmp_path / "lock"),
        "WRAPPER_RECEIPT": str(receipt),
        "DOCPLANE_SCHEMA_CATALOGUE_METRICS_FILE": metrics_env or str(metrics_dir / "docplane_schema_catalogue_trevarn.prom"),
    })
    result = subprocess.run(["bash", str(wrapper), *wrapper_args], env=env, capture_output=True, text=True)
    return result, json.loads(receipt.read_text()) if receipt.exists() else None, metrics_dir


def test_wrapper_passes_a_per_database_metrics_file(tmp_path):
    result, receipt, metrics_dir = _wrapper(tmp_path)
    assert result.returncode == 0, result.stderr
    assert receipt == {"args": ["--metrics-file", str(metrics_dir / "docplane_schema_catalogue_trevarn.prom")]}


def test_wrapper_never_passes_metrics_for_a_dry_run(tmp_path):
    result, receipt, _ = _wrapper(tmp_path, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert receipt == {"args": ["--dry-run"]}


def test_wrapper_skips_metrics_when_the_textfile_directory_is_absent(tmp_path):
    result, receipt, _ = _wrapper(tmp_path, make_dir=False)
    assert result.returncode == 0, result.stderr
    assert receipt == {"args": []}
    assert "metrics directory" in result.stderr and "not written" in result.stderr


def test_unlisted_schemas_excludes_listed_and_ignored():
    from schema_catalogue_source import unlisted_schemas
    existing = ["platform", "glanik", "public", "new_solution", "scratch"]
    assert unlisted_schemas(existing, ["platform", "glanik", "public"], ["scratch"]) == ["new_solution"]
    assert unlisted_schemas(existing, existing, []) == []


def test_user_schema_query_excludes_system_namespaces():
    from schema_catalogue_source import USER_SCHEMAS_SQL
    assert "pg_namespace" in USER_SCHEMAS_SQL and "information_schema" in USER_SCHEMAS_SQL
    assert "NOT LIKE 'pg\\_%'" in USER_SCHEMAS_SQL


def test_prometheus_label_escaping_order():
    assert schema_catalogue._escape_prometheus_label("ordinary_name") == "ordinary_name"
    assert schema_catalogue._escape_prometheus_label(r"a\b") == r"a\\b"
    assert schema_catalogue._escape_prometheus_label('a"b') == r'a\"b'
    assert schema_catalogue._escape_prometheus_label("a\nb") == r"a\nb"
    # Backslashes must be escaped before double quotes and newlines so newly
    # inserted escape prefixes are never double-escaped.
    assert schema_catalogue._escape_prometheus_label('a\\"b\nc') == r'a\\\"b\nc'


def test_coverage_metric_series_per_unlisted_schema(tmp_path):
    target = tmp_path / "m.prom"
    schema_catalogue.write_projection_metrics(str(target), artifact="schema-catalogue-trevarn", drift=False,
                                              success=True, unlisted=["new_solution", "zz"])
    text = target.read_text()
    series = _series(target)
    assert series['docplane_generated_projection_drift{artifact="schema-catalogue-trevarn"}'] == "0"
    assert series['docplane_generated_projection_reconcile_success{artifact="schema-catalogue-trevarn"}'] == "1"
    assert 'docplane_generated_projection_last_run_unixtime{artifact="schema-catalogue-trevarn"}' in series
    assert series['docplane_schema_catalogue_unlisted_schemas{artifact="schema-catalogue-trevarn"}'] == "2"
    assert series['docplane_schema_catalogue_unlisted_schema{artifact="schema-catalogue-trevarn",schema="new_solution"}'] == "1"
    assert series['docplane_schema_catalogue_unlisted_schema{artifact="schema-catalogue-trevarn",schema="zz"}'] == "1"
    assert text.count("# HELP") == 5 and text.count("# TYPE") == 5


def test_coverage_metric_zero_and_unknown(tmp_path):
    target = tmp_path / "m.prom"
    # Empty coverage: count 0 emitted, no per-schema series, reconciliation metrics preserved.
    schema_catalogue.write_projection_metrics(str(target), artifact="a", drift=False, success=True, unlisted=[])
    empty_text = target.read_text()
    series = _series(target)
    assert series['docplane_generated_projection_drift{artifact="a"}'] == "0"
    assert series['docplane_generated_projection_reconcile_success{artifact="a"}'] == "1"
    assert 'docplane_generated_projection_last_run_unixtime{artifact="a"}' in series
    assert series['docplane_schema_catalogue_unlisted_schemas{artifact="a"}'] == "0"
    assert not any(k.startswith("docplane_schema_catalogue_unlisted_schema{") for k in series)
    assert empty_text.count("# HELP") == 4 and empty_text.count("# TYPE") == 4

    # Unknown coverage (unlisted=None): both coverage families omitted, reconciliation metrics preserved.
    schema_catalogue.write_projection_metrics(str(target), artifact="a", drift=False, success=True)
    unknown_text = target.read_text()
    unknown_series = _series(target)
    assert unknown_series['docplane_generated_projection_drift{artifact="a"}'] == "0"
    assert unknown_series['docplane_generated_projection_reconcile_success{artifact="a"}'] == "1"
    assert 'docplane_generated_projection_last_run_unixtime{artifact="a"}' in unknown_series
    assert not any(k.startswith("docplane_schema_catalogue_unlisted") for k in unknown_series)
    assert unknown_text.count("# HELP") == 3 and unknown_text.count("# TYPE") == 3


def test_coverage_metric_escapes_special_characters_in_artifact_and_schema_labels(tmp_path):
    raw_artifact = 'schema-catalogue-a\\b"c\nd'
    escaped_artifact = 'schema-catalogue-a\\\\b\\"c\\nd'
    raw_schemas = [
        "ordinary",
        r"back\slash",
        'has"quote',
        "two\nlines",
        'combo\\"x\ny',
    ]
    expected_schemas = [
        "ordinary",
        r"back\\slash",
        r'has\"quote',
        r"two\nlines",
        r'combo\\\"x\ny',
    ]
    target = tmp_path / "special.prom"
    schema_catalogue.write_projection_metrics(
        str(target),
        artifact=raw_artifact,
        drift=True,
        success=True,
        unlisted=raw_schemas,
    )
    text = target.read_text()
    metric_lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    # Every metric must stay on one line: 3 reconciliation + 1 count + 5 per-schema = 9.
    assert len(metric_lines) == 9
    assert text.count("# HELP") == 5 and text.count("# TYPE") == 5

    series = _series(target)
    assert series[f'docplane_generated_projection_drift{{artifact="{escaped_artifact}"}}'] == "1"
    assert series[f'docplane_generated_projection_reconcile_success{{artifact="{escaped_artifact}"}}'] == "1"
    assert f'docplane_generated_projection_last_run_unixtime{{artifact="{escaped_artifact}"}}' in series
    assert series[f'docplane_schema_catalogue_unlisted_schemas{{artifact="{escaped_artifact}"}}'] == "5"
    for escaped_schema in expected_schemas:
        key = f'docplane_schema_catalogue_unlisted_schema{{artifact="{escaped_artifact}",schema="{escaped_schema}"}}'
        assert series[key] == "1"


def test_coverage_check_is_reporting_only_and_never_widens_or_breaks_reconciliation(monkeypatch, tmp_path, capsys):
    class Source:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    structure = {
        "docplane": {
            "comment": None,
            "tables": {},
            "views": {},
            "enums": {},
        }
    }
    structure_hash = schema_catalogue.fingerprint(structure)
    config = schema_catalogue.projection.load_config(schema_catalogue.config_path("docplane"))
    static_prov = {"environment": "unspecified", "source_identity": "unspecified"}
    pages = schema_catalogue.render_pages("docplane", "docplane", structure, structure_hash, config, static_prov)
    stored = {
        "source_fingerprint": structure_hash,
        "config_hash": schema_catalogue.projection.config_hash(config, static_prov),
        "projection_contract_version": schema_catalogue.PROJECTION_CONTRACT_VERSION,
    }
    artifact = {
        "artifact_id": "artifact-1",
        "artifact_key": "schema-catalogue-docplane",
        "source_entity_id": "database-1",
        "version": 4,
        "generator_version": schema_catalogue.GENERATOR_VERSION,
        "projection_contract_version": schema_catalogue.PROJECTION_CONTRACT_VERSION,
        "redaction_policy": "canonical",
        "status": "DECLARED",
        "target_page_paths": sorted(page["path"] for page in pages),
    }
    introspected_schemas: list[list[str]] = []

    def fake_introspect(_conn, schemas):
        introspected_schemas.append(list(schemas))
        return structure

    dsn_file = tmp_path / "dsn"
    dsn_file.write_text("postgresql://catalogue.invalid/docs", encoding="utf-8")
    token_file = tmp_path / "token"
    token_file.write_text("not-printed", encoding="utf-8")

    monkeypatch.setattr(schema_catalogue.psycopg2, "connect", lambda **_params: Source())
    monkeypatch.setattr(schema_catalogue, "introspect", fake_introspect)
    monkeypatch.setattr(schema_catalogue, "source_metadata", lambda *_: {
        "database_name": "docs", "server_version": "16.0",
    })
    monkeypatch.setattr(schema_catalogue, "ensure_entities", lambda *_: {
        "database_id": "database-1", "schema_ids": {"docplane": "schema-1"}, "stale_schema_ids": [],
    })
    monkeypatch.setattr(schema_catalogue, "current_artifact", lambda *_: artifact)
    monkeypatch.setattr(schema_catalogue, "last_generation_fingerprint", lambda *_: structure_hash)
    monkeypatch.setattr(schema_catalogue, "last_generation_observation_id", lambda *_: "generation-obs-1")
    monkeypatch.setattr(schema_catalogue, "current_projection", lambda *_: stored)
    monkeypatch.setattr(
        schema_catalogue, "page_ids_for_paths",
        lambda _client, paths: {path: f"id-{index}" for index, path in enumerate(paths)},
    )
    monkeypatch.setattr(schema_catalogue, "reconcile_catalogues", lambda *_a, **_k: [])
    monkeypatch.setattr(
        schema_catalogue, "publish_pages",
        lambda *_a, **_k: pytest.fail("coverage reporting must never trigger publication"),
    )
    monkeypatch.setattr(
        schema_catalogue, "publish_projection",
        lambda *_a, **_k: pytest.fail("coverage reporting must never rewrite projection"),
    )
    monkeypatch.setattr(
        schema_catalogue, "emit_generation",
        lambda *_a, **_k: pytest.fail("coverage reporting must never emit generation"),
    )
    monkeypatch.setenv("CATALOGUE_SOURCE_DSN_FILE", str(dsn_file))
    monkeypatch.setenv("DOCPLANE_SCHEMA_CATALOGUE_TOKEN_FILE", str(token_file))
    monkeypatch.delenv("CATALOGUE_SOURCE_DSN", raising=False)
    monkeypatch.delenv("DOCPLANE_SCHEMA_CATALOGUE_TOKEN", raising=False)
    monkeypatch.setenv("CATALOGUE_DB_KEY", "docplane")
    monkeypatch.setenv("CATALOGUE_SCHEMAS", "docplane")
    monkeypatch.setenv("DOCPLANE_API", "https://docplane.invalid")
    monkeypatch.delenv("CATALOGUE_ENVIRONMENT", raising=False)
    monkeypatch.delenv("CATALOGUE_SOURCE_IDENTITY", raising=False)
    monkeypatch.delenv("CATALOGUE_CONFIG", raising=False)
    monkeypatch.delenv("CATALOGUE_LEDGER_TABLE", raising=False)
    monkeypatch.delenv("CATALOGUE_SCHEMAS_IGNORED", raising=False)

    # 1. Coverage read failure never fails the run and omits coverage metrics (unknown).
    def broken_coverage(_conn):
        raise RuntimeError("pg_namespace blocked")

    monkeypatch.setattr(schema_catalogue, "database_schemas", broken_coverage)
    target = tmp_path / "coverage.prom"
    assert schema_catalogue.main(["--metrics-file", str(target)]) == 0
    captured = capsys.readouterr()
    assert "metric not emitted" in captured.err
    series = _series(target)
    assert series['docplane_generated_projection_drift{artifact="schema-catalogue-docplane"}'] == "0"
    assert series['docplane_generated_projection_reconcile_success{artifact="schema-catalogue-docplane"}'] == "1"
    assert not any(k.startswith("docplane_schema_catalogue_unlisted") for k in series)

    # 2. Unlisted schema with special characters is reported escaped without widening introspection.
    monkeypatch.setattr(schema_catalogue, "database_schemas", lambda _conn: ["docplane", 'odd"schema\\1\nx'])
    assert schema_catalogue.main(["--metrics-file", str(target)]) == 0
    assert introspected_schemas == [["docplane"], ["docplane"]]
    series = _series(target)
    assert series['docplane_generated_projection_reconcile_success{artifact="schema-catalogue-docplane"}'] == "1"
    assert series['docplane_schema_catalogue_unlisted_schemas{artifact="schema-catalogue-docplane"}'] == "1"
    assert series['docplane_schema_catalogue_unlisted_schema{artifact="schema-catalogue-docplane",schema="odd\\"schema\\\\1\\nx"}'] == "1"

