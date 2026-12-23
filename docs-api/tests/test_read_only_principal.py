"""READ_ONLY credentials (#61, #81) on a real migrated PostgreSQL.

A READ_ONLY principal reads everything a contributor reads and mutates nothing,
apart from revoking its own token. These tests prove the authorization boundary
route by route, the issuance strictness, self-revocation, and that a rollback to
an API that predates READ_ONLY cannot turn a read-only credential into a
contributor. Every identity, page and token here is synthetic.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from uuid import uuid4

import pytest

if not os.environ.get("DB_HOST"):
    pytest.skip("requires the migrated disposable PostgreSQL", allow_module_level=True)

os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "read-only-bootstrap")

from fastapi.testclient import TestClient

from app.application import app
from app.db import get_conn

client = TestClient(app)
BOOTSTRAP = {"X-DocPlane-Bootstrap-Token": os.environ["DOCPLANE_BOOTSTRAP_TOKEN"]}
NIL = "00000000-0000-0000-0000-000000000000"


def _key() -> str:
    return str(uuid4())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


def _issue(**extra) -> dict:
    response = client.post("/api/v1/bootstrap/principals", headers=BOOTSTRAP, json={
        "display_name": "ro-e2e-" + uuid4().hex[:8], "principal_kind": "AGENT", **extra})
    assert response.status_code == 201, response.text
    return response.json()


def _more_token(principal_id: str) -> str:
    response = client.post(
        f"/api/v1/bootstrap/principals/{principal_id}/tokens",
        headers={**BOOTSTRAP, "Idempotency-Key": _key()},
        json={"description": "second synthetic token"})
    assert response.status_code == 201, response.text
    return response.json()["token"]


def _principal_count() -> int:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docplane.principals")
        return cur.fetchone()[0]


def _token_count() -> int:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docplane.api_tokens")
        return cur.fetchone()[0]


def _state() -> dict[str, str]:
    """Content digest of every application table. last_used_at is authentication
    accounting, which a read-only credential is allowed to move, so it is ignored."""
    digests: dict[str, str] = {}
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT schemaname, tablename FROM pg_tables "
            "WHERE schemaname IN ('docs','docplane','model','observe','work') ORDER BY 1, 2")
        for schema, table in cur.fetchall():
            cur.execute(
                f"SELECT md5(COALESCE(string_agg(r, ',' ORDER BY r), '')) FROM "
                f"(SELECT (to_jsonb(t) - 'last_used_at')::text AS r FROM {schema}.{table} t) s")
            digests[f"{schema}.{table}"] = cur.fetchone()[0]
    return digests


@pytest.fixture(scope="module")
def env():
    contributor = _issue()
    read_only = _issue(read_only=True)
    return {"contributor": contributor, "ro": read_only,
            "c": _bearer(contributor["token"]), "r": _bearer(read_only["token"])}


# ---------------------------------------------------------------- issuance ---

def test_bootstrap_read_only_issuance_is_described_accurately(env):
    issued = env["ro"]
    assert issued["role"] == "READ_ONLY" and issued["authorization_mode"] == "READ_ONLY"
    me = client.get("/api/v1/me", headers=env["r"]).json()
    assert me["role"] == "READ_ONLY" and me["read_only"] is True
    assert me["authorization_mode"] == "READ_ONLY" and me["write_scope"] is None
    caps = client.get("/api/v1/capabilities", headers=env["r"]).json()
    assert caps["principal"]["read_only"] is True
    assert caps["documents"] == {**caps["documents"], "read": True, "author": False, "publish": False, "rollback": False}
    assert caps["events"] == {"append": False, "subscribe": True}


def test_omitting_read_only_keeps_the_existing_contributor(env):
    assert env["contributor"]["role"] == "CONTRIBUTOR"
    assert env["contributor"]["authorization_mode"] == "CONTRIBUTOR"
    me = client.get("/api/v1/me", headers=env["c"]).json()
    assert me["role"] == "CONTRIBUTOR" and me["read_only"] is False
    caps = client.get("/api/v1/capabilities", headers=env["c"]).json()
    assert caps["documents"]["author"] is True and caps["events"]["append"] is True
    explicit_false = _issue(read_only=False)
    assert explicit_false["authorization_mode"] == "CONTRIBUTOR"


@pytest.mark.parametrize("payload", [
    {"read_onyl": True},                         # typo: must not silently issue a contributor
    {"readonly": True},
    {"read_only": None},                         # explicit null is refused, not read as false
    {"read_only": "true"},                       # strict boolean, no coercion
    {"read_only": 1},
    {"read_only": "yes"},
    {"read_only": True, "write_scope": {"work_write": True}},
    {"read_only": True, "principal_kind": "AUTOMATION",
     "artifact_scopes": [{"artifact_key": "a", "operation": "OBSERVE", "observation_kind": "FRESHNESS_CHECK"}]},
])
def test_bootstrap_rejects_malformed_or_contradictory_read_only_requests(payload):
    before = (_principal_count(), _token_count())
    response = client.post("/api/v1/bootstrap/principals", headers=BOOTSTRAP, json={
        "display_name": "ro-bad", "principal_kind": "AGENT", **payload})
    assert response.status_code == 422, response.text
    assert (_principal_count(), _token_count()) == before


def test_additional_token_for_a_read_only_principal_is_read_only(env):
    second = _more_token(env["ro"]["principal_id"])
    assert client.get("/api/v1/me", headers=_bearer(second)).json()["role"] == "READ_ONLY"
    assert client.post("/api/v1/changes", headers={**_bearer(second), "Idempotency-Key": _key()},
                       json={"title": "t", "purpose": "p"}).status_code == 403


@pytest.fixture
def private_fabric(monkeypatch):
    monkeypatch.setenv("DOCPLANE_ACCESS_PROFILE", "private_fabric")
    monkeypatch.setenv("DOCPLANE_SELF_ISSUE_TTL_SECONDS", "3600")
    monkeypatch.setenv("DOCPLANE_SELF_ISSUE_SOURCE_BURST_LIMIT", "1000")
    monkeypatch.setenv("DOCPLANE_SELF_ISSUE_SOURCE_LIMIT_PER_HOUR", "1000")
    monkeypatch.setenv("DOCPLANE_SELF_ISSUE_GLOBAL_LIMIT_PER_HOUR", "1000")


FABRIC = {"X-DocPlane-Fabric-Admission": "1", "X-DocPlane-Source-IP": "192.0.2.10"}


def test_self_issued_read_only_token(private_fabric):
    response = client.post("/api/v1/auth/self-issue", headers=FABRIC,
                           json={"display_name": "ro-self", "read_only": True})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["role"] == "READ_ONLY" and body["authorization_mode"] == "READ_ONLY"
    assert body["expires_at"] is not None
    headers = _bearer(body["token"])
    assert client.get("/api/v1/me", headers=headers).json()["read_only"] is True
    assert client.get("/api/v1/pages", headers=headers).status_code == 200
    assert client.post("/api/v1/changes", headers={**headers, "Idempotency-Key": _key()},
                       json={"title": "t", "purpose": "p"}).status_code == 403
    plain = client.post("/api/v1/auth/self-issue", headers=FABRIC, json={"display_name": "plain"}).json()
    assert plain["role"] == "CONTRIBUTOR"
    assert client.post("/api/v1/auth/self-issue", headers=FABRIC).json()["role"] == "CONTRIBUTOR"


@pytest.mark.parametrize("payload", [
    {"read_onyl": True}, {"readOnly": True}, {"read_only": "true"}, {"read_only": 1},
    {"read_only": None}, {"display_name": "x", "role": "READ_ONLY"}, {"write_scope": {"work_write": True}},
])
def test_self_issue_rejects_unknown_fields_and_invalid_types(private_fabric, payload):
    before = (_principal_count(), _token_count())
    response = client.post("/api/v1/auth/self-issue", headers=FABRIC, json=payload)
    assert response.status_code == 422, response.text
    assert (_principal_count(), _token_count()) == before, "a typo must never mint a contributor"


# ------------------------------------------------------- reads still work ---

def test_ordinary_reads_succeed_for_read_only(env):
    for path in ("/api/v1/me", "/api/v1/capabilities", "/api/v1/pages", "/api/v1/search?q=docplane",
                 "/api/v1/initiatives", "/api/v1/work/queues", "/api/v1/model/entities",
                 "/api/v1/model/artifacts", "/api/v1/observe/coverage", "/api/v1/redirects",
                 "/api/v1/certification/status", "/api/v1/events", "/api/v1/workspaces"):
        ro = client.get(path, headers=env["r"])
        contributor = client.get(path, headers=env["c"])
        assert contributor.status_code == ro.status_code, path
        assert ro.status_code < 500, path
    assert client.get("/api/v1/pages", headers=env["r"]).status_code == 200
    assert client.get("/api/v1/initiatives", headers=env["r"]).status_code == 200


# --------------------------------------------- authorization boundary sweep ---

def _fill(path: str) -> str:
    return re.sub(r"\{[^}]*(?:id|ID)[^}]*\}", NIL, re.sub(r"\{[^}]+\}", "x", path))


def _routes(methods: set[str]):
    schema = app.openapi()
    for path, operations in sorted(schema["paths"].items()):
        for method, operation in sorted(operations.items()):
            if method.upper() in methods:
                # operator-bootstrap operations declare their own scheme, not the bearer one
                yield method.upper(), path, any(set(req) - {"DocPlaneBootstrapToken"} for req in operation.get("security", []))


def test_every_mutating_route_refuses_a_read_only_credential_without_state_change(env):
    # the control: a contributor can mutate, so a 403 below is the credential, not the route
    created = client.post("/api/v1/changes", headers={**env["c"], "Idempotency-Key": _key()},
                          json={"title": "control", "purpose": "control"})
    assert created.status_code == 201, created.text

    mutating = list(_routes({"POST", "PUT", "PATCH", "DELETE"}))
    assert len(mutating) > 50, "route enumeration must not be vacuous"
    before = _state()
    problems = []
    for method, path, bearer_gated in mutating:
        if path == "/api/v1/auth/self-revoke":
            continue
        response = client.request(method, _fill(path), headers={**env["r"], "Idempotency-Key": _key()}, json={})
        detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else None
        code = detail.get("code") if isinstance(detail, dict) else None
        if bearer_gated:
            if (response.status_code, code) != (403, "PRINCIPAL_READ_ONLY"):
                problems.append((method, path, response.status_code, code))
        elif "/bootstrap/" in path:
            # a bearer credential, read-only or not, is not the bootstrap token
            if (response.status_code, code) != (403, "BOOTSTRAP_TOKEN_REQUIRED"):
                problems.append((method, path, response.status_code, code))
        elif response.status_code not in {401, 403, 404, 422}:
            problems.append((method, path, response.status_code, code))
    assert problems == []
    assert _state() == before


def test_no_read_route_changes_application_state(env):
    reads = [(m, p) for m, p, _ in _routes({"GET"}) if p not in {"/api/v1/events"}]
    assert len(reads) > 40
    before = _state()
    for _method, path in reads:
        response = client.get(_fill(path), headers=env["r"])
        assert response.status_code < 500, (path, response.status_code)
    assert _state() == before


def test_head_and_options_are_not_a_mutation_path(env):
    before = _state()
    assert client.head("/api/v1/pages", headers=env["r"]).status_code in {200, 405}
    client.options("/api/v1/changes", headers=env["r"])
    assert _state() == before


def test_read_only_cannot_mutate_work_model_observe_or_publication_specifically(env):
    before = _state()
    attempts = [
        ("POST", "/api/v1/initiatives", {"initiative_key": "ro-x"}),
        ("POST", f"/api/v1/initiatives/{NIL}/activities", {}),
        ("POST", "/api/v1/work/captures", {"title": "x"}),
        ("POST", "/api/v1/model/entities", {}),
        ("POST", "/api/v1/observations", {}),
        ("POST", "/api/v1/changes", {"title": "t", "purpose": "p"}),
        ("POST", f"/api/v1/changes/{NIL}/validate", {}),
        ("POST", f"/api/v1/changes/{NIL}/publish", {}),
        ("POST", f"/api/v1/pages/{NIL}/replace", {}),
        ("POST", "/api/v1/events/batch", {}),
        ("POST", "/api/v1/verification-requests", {}),
        ("POST", "/api/v1/reorganisation/plans", {}),
    ]
    for method, path, body in attempts:
        response = client.request(method, path, headers={**env["r"], "Idempotency-Key": _key()}, json=body)
        assert response.status_code == 403, (path, response.text)
        assert response.json()["detail"]["code"] == "PRINCIPAL_READ_ONLY"
    assert _state() == before


# ----------------------------------------------------------- self-revoke ---

def test_self_revoke_revokes_only_the_presented_token(env):
    principal = _issue(read_only=True)
    keep = _more_token(principal["principal_id"])
    other_principal = _issue()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT token_id::text FROM docplane.api_tokens WHERE principal_id = %s AND revoked_at IS NULL",
                    (principal["principal_id"],))
        ids = {row[0] for row in cur.fetchall()}
    assert len(ids) == 2

    # a caller-supplied token id is ignored: only the presented token can be revoked
    other_id = next(iter(ids))
    response = client.post("/api/v1/auth/self-revoke?token_id=" + other_id, headers=_bearer(principal["token"]),
                           json={"token_id": other_id, "principal_id": other_principal["principal_id"]})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["principal_status"] == "ACTIVE_READ_ONLY" and body["token_status"] == "REVOKED"
    assert body["principal_id"] == principal["principal_id"]
    assert principal["token"] not in json.dumps(body)

    # immediate effect on the revoked token, every route and method
    after = client.get("/api/v1/me", headers=_bearer(principal["token"]))
    assert after.status_code == 403 and after.json()["detail"]["code"] == "AUTH_PRINCIPAL_INACTIVE"
    again = client.post("/api/v1/auth/self-revoke", headers=_bearer(principal["token"]))
    assert again.status_code == 403
    # the principal's other token, and an unrelated principal, are untouched
    assert client.get("/api/v1/me", headers=_bearer(keep)).status_code == 200
    assert client.get("/api/v1/me", headers=_bearer(other_principal["token"])).status_code == 200
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status FROM docplane.principals WHERE principal_id = %s", (principal["principal_id"],))
        assert cur.fetchone()[0] == "ACTIVE_READ_ONLY"
        cur.execute("SELECT count(*) FROM docplane.api_tokens WHERE principal_id = %s AND revoked_at IS NULL",
                    (principal["principal_id"],))
        assert cur.fetchone()[0] == 1


def test_self_revoke_requires_a_valid_credential_and_is_audited_without_credential_material():
    assert client.post("/api/v1/auth/self-revoke").status_code == 401
    assert client.post("/api/v1/auth/self-revoke", headers=_bearer("dp_not_a_token")).status_code == 401
    issued = _issue(read_only=True)
    assert client.post("/api/v1/auth/self-revoke", headers=_bearer(issued["token"])).status_code == 200
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT metadata::text, principal_id::text, actor_class FROM docplane.events "
                    "WHERE event_type = 'AUTH_TOKEN_SELF_REVOKED' AND metadata->>'principal_id' = %s",
                    (issued["principal_id"],))
        rows = cur.fetchall()
    assert len(rows) == 1
    text = rows[0][0]
    assert rows[0][1] == issued["principal_id"]
    assert issued["token"] not in text
    assert hashlib.sha256(issued["token"].encode()).hexdigest() not in text


def test_contributors_and_scoped_contributors_can_self_revoke_too():
    for extra in ({}, {"write_scope": {"work_write": True}}):
        issued = _issue(**extra)
        assert client.post("/api/v1/auth/self-revoke", headers=_bearer(issued["token"])).status_code == 200
        assert client.get("/api/v1/me", headers=_bearer(issued["token"])).status_code == 403


# ------------------------------------------------------------- rollback ---

def test_a_read_only_principal_is_never_active_in_the_database(env):
    """The previous API authenticates only status 'ACTIVE'. The schema guarantees a
    READ_ONLY principal can never hold it, whoever writes the row."""
    import psycopg2

    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, authorization_mode FROM docplane.principals WHERE principal_id = %s",
                    (env["ro"]["principal_id"],))
        assert cur.fetchone() == ("ACTIVE_READ_ONLY", "READ_ONLY")
        for statement, args in (
            ("INSERT INTO docplane.principals (display_name, principal_kind, authorization_mode, status) "
             "VALUES ('x', 'AGENT', 'READ_ONLY', 'ACTIVE')", ()),
            # what an operator on the previous API would run to "reactivate" the principal
            ("UPDATE docplane.principals SET status = 'ACTIVE' WHERE principal_id = %s", (env["ro"]["principal_id"],)),
            ("INSERT INTO docplane.principals (display_name, principal_kind, authorization_mode, status) "
             "VALUES ('x', 'AGENT', 'CONTRIBUTOR', 'ACTIVE_READ_ONLY')", ()),
            ("INSERT INTO docplane.principals (display_name, principal_kind, authorization_mode, status) "
             "VALUES ('x', 'AGENT', 'READ_ONLY', 'READ_ONLY')", ()),
        ):
            with pytest.raises(psycopg2.errors.CheckViolation):
                cur.execute(statement, args)
            conn.rollback()
        # suspension and revocation of a read-only principal remain available
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind, authorization_mode, status) "
                    "VALUES ('susp', 'AGENT', 'READ_ONLY', 'SUSPENDED') RETURNING principal_id")
        assert cur.fetchone() is not None
        conn.rollback()


def test_a_suspended_read_only_principal_is_refused_and_can_be_restored():
    issued = _issue(read_only=True)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE docplane.principals SET status = 'SUSPENDED' WHERE principal_id = %s", (issued["principal_id"],))
        conn.commit()
    assert client.get("/api/v1/me", headers=_bearer(issued["token"])).status_code == 403
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE docplane.principals SET status = 'ACTIVE_READ_ONLY' WHERE principal_id = %s", (issued["principal_id"],))
        conn.commit()
    assert client.get("/api/v1/me", headers=_bearer(issued["token"])).status_code == 200


def test_bootstrap_read_only_flag_values():
    assert _issue()["authorization_mode"] == "CONTRIBUTOR"                      # omitted
    assert _issue(read_only=False)["authorization_mode"] == "CONTRIBUTOR"       # explicit false
    assert _issue(read_only=True)["authorization_mode"] == "READ_ONLY"          # explicit true


PREVIOUS = os.environ.get("DOCPLANE_PREVIOUS_API_DIR")

_PREVIOUS_PROBE = r"""
import json, os, sys
os.environ.setdefault("DOCPLANE_EVENT_CURSOR_SECRET", "previous-api-cursor-secret-0123456789")
from fastapi.testclient import TestClient
from app.application import app
c = TestClient(app)
cfg = json.loads(sys.argv[1])
def hdr(t): return {"Authorization": "Bearer " + t}
out = {}
for name, token in cfg["tokens"].items():
    me = c.get("/api/v1/me", headers=hdr(token))
    wr = c.post("/api/v1/changes", headers={**hdr(token), "Idempotency-Key": name + "-k"},
                json={"title": "t", "purpose": "p"})
    out[name] = [me.status_code, wr.status_code]
issue = c.post("/api/v1/bootstrap/principals/%s/tokens" % cfg["ro_principal"],
               headers={"X-DocPlane-Bootstrap-Token": cfg["bootstrap"], "Idempotency-Key": "prev-issue-1"},
               json={"description": "issued by the previous API"})
out["previous_bootstrap_token_issue"] = [issue.status_code, (issue.json().get("detail") or {}).get("code")]
print(json.dumps(out))
"""


@pytest.mark.skipif(not PREVIOUS, reason="set DOCPLANE_PREVIOUS_API_DIR to a checkout of the previous API (CI does)")
def test_the_previous_api_cannot_authenticate_a_read_only_identity(env):
    """Run the REAL previous docs-api, from a checkout that predates READ_ONLY, against
    this migrated database. Whatever token a READ_ONLY principal holds, including one
    the previous code itself would accept by digest, the previous code refuses it."""
    ro = _issue(read_only=True)
    # worst case: a token the previous API would accept on digest alone (plain sha256)
    planted = "dp_previous_api_probe_" + uuid4().hex
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.api_tokens (principal_id, token_hash, token_prefix) VALUES (%s, %s, %s)",
                    (ro["principal_id"], hashlib.sha256(planted.encode()).hexdigest(), planted[:12]))
        conn.commit()
    cfg = {"bootstrap": os.environ["DOCPLANE_BOOTSTRAP_TOKEN"], "ro_principal": ro["principal_id"],
           "tokens": {"read_only": ro["token"], "planted_plain_digest": planted,
                      "contributor_control": env["contributor"]["token"]}}
    probe = subprocess.run(
        [sys.executable, "-c", _PREVIOUS_PROBE, json.dumps(cfg)],
        cwd=PREVIOUS, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": os.path.join(PREVIOUS, "docs-api") + os.pathsep + os.path.join(PREVIOUS, "dashboard")
             + os.pathsep + PREVIOUS})
    assert probe.returncode == 0, probe.stderr[-2000:]
    out = json.loads(probe.stdout.strip().splitlines()[-1])
    assert out["contributor_control"] == [200, 201], "the previous API itself must be working"
    assert out["read_only"] == [403, 403]
    assert out["planted_plain_digest"] == [403, 403]
    assert out["previous_bootstrap_token_issue"] == [409, "PRINCIPAL_NOT_ACTIVE"]


def test_migration_admits_read_only_and_still_rejects_unknown_modes():
    import psycopg2
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind, authorization_mode, status) "
                    "VALUES ('mig-ro', 'HUMAN', 'READ_ONLY', 'ACTIVE_READ_ONLY') RETURNING principal_id")
        assert cur.fetchone() is not None
        conn.commit()
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute("INSERT INTO docplane.principals (display_name, principal_kind, authorization_mode) "
                        "VALUES ('mig-bad', 'HUMAN', 'READ_ONLYY')")
        conn.rollback()
