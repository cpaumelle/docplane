"""The shared generated-projection metrics writer.

Every generated projection publishes the SAME three series, separated by the `artifact` label,
so one set of alerts covers all of them and a new projection cannot quietly invent a metric
name nobody reads. These tests pin the contract the alerts depend on.

Inert: no DocPlane, no credentials, no network. It lives here rather than in scripts/tests
because schema_catalogue imports psycopg2, and that suite installs pytest alone.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def _write(tmp_path, **kwargs):
    import schema_catalogue as sc
    target = tmp_path / "sub" / "projection.prom"
    sc.write_projection_metrics(str(target), **kwargs)
    return target


def test_series_names_and_label(tmp_path):
    target = _write(tmp_path, artifact="meter-list-hub2.prometheus", drift=False, success=True)
    text = target.read_text()
    assert 'docplane_generated_projection_drift{artifact="meter-list-hub2.prometheus"} 0' in text
    assert 'docplane_generated_projection_reconcile_success{artifact="meter-list-hub2.prometheus"} 1' in text
    assert 'docplane_generated_projection_last_run_unixtime{artifact="meter-list-hub2.prometheus"}' in text
    # Each series is declared, or the collector rejects the file.
    assert text.count("# HELP") == 3 and text.count("# TYPE") == 3


def test_drift_and_failure_are_reported_as_one(tmp_path):
    text = _write(tmp_path, artifact="work-catalogue", drift=True, success=False).read_text()
    assert 'docplane_generated_projection_drift{artifact="work-catalogue"} 1' in text
    assert 'docplane_generated_projection_reconcile_success{artifact="work-catalogue"} 0' in text


def test_two_artifacts_do_not_collide(tmp_path):
    a = _write(tmp_path / "a", artifact="work-catalogue", drift=False, success=True).read_text()
    b = _write(tmp_path / "b", artifact="meter-list-hub2.prometheus", drift=True, success=True).read_text()
    assert 'artifact="work-catalogue"' in a and 'artifact="meter-list' not in a
    assert 'artifact="meter-list-hub2.prometheus"' in b and 'artifact="work-catalogue"' not in b


def test_file_is_readable_by_the_collector_and_left_complete(tmp_path):
    target = _write(tmp_path, artifact="work-catalogue", drift=False, success=True)
    assert oct(target.stat().st_mode)[-3:] == "644"
    # The rename is atomic, so no partial temp file is left behind to be scraped.
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_rewrite_replaces_rather_than_appends(tmp_path):
    target = _write(tmp_path, artifact="work-catalogue", drift=True, success=True)
    import schema_catalogue as sc
    sc.write_projection_metrics(str(target), artifact="work-catalogue", drift=False, success=True)
    text = target.read_text()
    assert text.count("docplane_generated_projection_drift{") == 1
    assert 'docplane_generated_projection_drift{artifact="work-catalogue"} 0' in text


def test_artifact_label_escapes_backslashes_quotes_and_newlines(tmp_path):
    raw_artifact = 'proj\\name"quoted\nline2'
    escaped = 'proj\\\\name\\"quoted\\nline2'
    target = _write(tmp_path, artifact=raw_artifact, drift=False, success=True)
    text = target.read_text()
    lines = text.splitlines()
    # No raw newline from the label value may split a series line.
    assert len([line for line in lines if line and not line.startswith("#")]) == 3
    assert text.count("# HELP") == 3 and text.count("# TYPE") == 3
    assert f'docplane_generated_projection_drift{{artifact="{escaped}"}} 0' in lines
    assert f'docplane_generated_projection_reconcile_success{{artifact="{escaped}"}} 1' in lines
    assert any(
        line.startswith(f'docplane_generated_projection_last_run_unixtime{{artifact="{escaped}"}} ')
        for line in lines
    )
