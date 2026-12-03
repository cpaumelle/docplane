"""FINANCIAL_IDENTIFIERS content guard: synthetic positives and negatives.

Every positive below is a published specimen or an invented value, never a
real account or card.
"""
from __future__ import annotations

import json

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import content_guard
from app.agent_auth import Principal, WriteScope
from app.content_guard import GUARD_FINANCIAL_IDENTIFIERS, financial_rule, scan_payload

POSITIVES = [
    ("£1,250.00 moved", "currency_amount"),
    ("about 1250 EUR in total", "currency_amount"),
    ("USD 99.99", "currency_amount"),
    ("€ 12", "currency_amount"),
    ("12.50€", "currency_amount"),
    ("$40k budget", "currency_amount"),
    ("CHF 3.000,50", "currency_amount"),
    ("12,345.67", "decimal_amount"),
    ("12.345,67", "decimal_amount"),
    ("12 345,67", "decimal_amount"),
    ("total 1,234,567.89 for the year", "decimal_amount"),
    ("1.234.567,00", "decimal_amount"),
    ("1'234.56", "decimal_amount"),
    ("12\u00a0345,67", "decimal_amount"),
    ("12\u202f345.67 moved", "decimal_amount"),
    ("(4,500.00)", "decimal_amount"),
    ("pay GB82 WEST 1234 5698 7654 32 today", "iban"),
    ("DE89370400440532013000", "iban"),
    ("card 4111 1111 1111 1111", "card_number"),
    ("5555-5555-5555-4444", "card_number"),
    ("sorted under 12-34-56", "sort_code"),
    ("sort code 123456", "sort_code"),
    ("account number 12345678", "account_number"),
    ("acct: 87654321", "account_number"),
    ("BIC NWBKGB2L", "bic"),
    ("SWIFT: DEUTDEFF", "bic"),
]

NEGATIVES = [
    "8242 files restored and 8242 live",
    "2551808 bytes, sha256 MATCH (57ea4ad8891f)",
    "commit 9170b5c8615066c154c11df79e0ff657c6593e44",
    "2026-12-03T08:03:48Z",
    "rows: 1,204 imported, 3 skipped",
    "Python 3.13.9 venv, fava 1.31",
    "uvicorn on 10.44.1.245:5004",
    "revision 5cb9d066-0e99-40a0-bab2-a90bfe6e12c5",
    "initiative 6d0a4cdd-2213-4f06-b3df-10e724ba5039",
    "verify 21/21 passed",
    "PR #1566 merged",
    "ECB EUR and USD rates in GBP are in the ledger",
    "state DONE_IN_RECORD, mode CONTRIBUTOR, REDIRECT, ARCHIVED",
    "HH-ISO-CHECK and S1-PACKAGE stay open",
    "snapshot ct/8145/2026-12-03T06:30:07Z, key e6:82:ec",
    "retention 14 daily, 8 weekly, 12 monthly",
    "4 vCPUs, 2 GiB memory and a 32 GiB disk",
    "listen on port 8080",
    "token prefix dp_AbCdEf123",
    "13 143 transactions imported",
    "13 143",
    "rows: 12,345 imported",
    "version 1.234.567",
    "release 2.101.12 tagged",
    "fava 1.31 and Python 3.13.9",
    "took 12.34 seconds",
    "1,234.567 kg",
    "12,345.678",
    "12,345.67.8",
    "x12,345.67",
    "2026-12-03 and 03.12.2026",
    "10.44.1.245 and 10.0.0.1",
    "items 1, 234, 56",
    "sha 0f3ccb1 and uuid 6d0a4cdd-2213-4f06-b3df-10e724ba5039",
    "",
]


@pytest.mark.parametrize(("text", "rule"), POSITIVES)
def test_positive_is_refused_by_its_rule(text, rule):
    assert financial_rule(text) == rule


@pytest.mark.parametrize("text", NEGATIVES)
def test_negative_passes(text):
    assert financial_rule(text) is None


def test_scan_reports_pointer_and_never_the_text():
    body = json.dumps({"changes": [{"item": {"reason": "Moved £1,250.00 today", "title": "ok"}}]}).encode()
    assert scan_payload(GUARD_FINANCIAL_IDENTIFIERS, body) == ("currency_amount", "/changes/0/item/reason")


def test_scan_omits_pointer_when_a_key_matches():
    body = json.dumps({"payload": {"GB82 WEST 1234 5698 7654 32": "x"}}).encode()
    assert scan_payload(GUARD_FINANCIAL_IDENTIFIERS, body) == ("iban", None)


def test_scan_checks_query_values_and_non_json_bodies():
    assert scan_payload(GUARD_FINANCIAL_IDENTIFIERS, b"", "note=EUR%2012") == ("currency_amount", None)
    assert scan_payload(GUARD_FINANCIAL_IDENTIFIERS, b"sort code 123456") == ("sort_code", None)
    assert scan_payload(GUARD_FINANCIAL_IDENTIFIERS, b'{"summary": "8242 files"}') is None


def _guarded(monkeypatch, guard=GUARD_FINANCIAL_IDENTIFIERS):
    principal = Principal(
        "p-guarded", "AGENT", "guarded", "t-1",
        authorization_mode="SCOPED_CONTRIBUTOR",
        write_scope=WriteScope(True, ("team/",), guard),
    )
    monkeypatch.setattr(content_guard, "authenticate", lambda _authorization: principal)


def test_dependency_refuses_without_echo(monkeypatch):
    from fastapi import Depends, FastAPI

    _guarded(monkeypatch)
    app = FastAPI(dependencies=[Depends(content_guard.enforce_content_guard)])

    @app.post("/w")
    def write(body: dict):
        return {"ok": True}

    client = TestClient(app)
    secret = "Moved £1,250.00 to GB82 WEST 1234 5698 7654 32"
    refused = client.post("/w", json={"text": secret}, headers={"Authorization": "Bearer x"})
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert detail["code"] == "CONTENT_GUARD_REFUSED"
    assert detail["rule"] == "currency_amount"
    assert detail["field"] == "/text"
    assert "1,250" not in refused.text and "WEST" not in refused.text
    assert client.post("/w", json={"text": "8242 files"}, headers={"Authorization": "Bearer x"}).status_code == 200
    # Reads are never scanned.
    assert client.get("/w?note=EUR%2012").status_code == 405


def test_dependency_ignores_unguarded_and_unauthenticated(monkeypatch):
    from fastapi import Depends, FastAPI

    app = FastAPI(dependencies=[Depends(content_guard.enforce_content_guard)])

    @app.post("/w")
    def write(body: dict):
        return {"ok": True}

    client = TestClient(app)
    monkeypatch.setattr(content_guard, "authenticate", lambda _a: Principal("p", "AGENT", "plain", "t"))
    assert client.post("/w", json={"text": "£5"}, headers={"Authorization": "Bearer x"}).status_code == 200

    def unauthenticated(_a):
        raise HTTPException(status_code=401, detail={"code": "AUTH_TOKEN_INVALID"})

    monkeypatch.setattr(content_guard, "authenticate", unauthenticated)
    # The route's own auth dependency, not the guard, reports auth failures.
    assert client.post("/w", json={"text": "£5"}, headers={"Authorization": "Bearer x"}).status_code == 200


def test_every_write_route_of_the_application_runs_the_guard():
    from app.application import app

    missing = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if not (route.methods or set()) - {"GET", "HEAD", "OPTIONS"}:
            continue
        calls = [dep.call for dep in route.dependant.dependencies]
        if content_guard.enforce_content_guard not in calls:
            missing.append(f"{sorted(route.methods)} {route.path}")
    assert missing == []
