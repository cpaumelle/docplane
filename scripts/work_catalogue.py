#!/usr/bin/env python3
"""Work-catalogue generator — the third pass through the generated-artifact
machinery (after the schema catalogue and the meter list).

The work domain lives in ``work.*`` tables and is *acted on* in the dashboard;
this generator gives it a browsable, read-only surface on the published site:
one catalogue page, ``work/index.md``, rendered from live initiative state so a
reader can survey the roadmap, check on soaks, or pick the next sprint
candidate without opening the dashboard. Each open initiative is one anchored
entry (``work/index.md#<initiative_key>``) with a bounded recent-activity
preview; the complete history is the WORK record, read through the API or the
MCP ``docplane_work_get`` tool, never a page per initiative. The site never becomes a second
write path — every page links back to the dashboard for action.

Contract, identical to the sibling generators:

  - deterministic rendering (no wall clock in content) over a projection of
    the work API; the sha256 of that rendering is the source fingerprint;
  - an UNCHANGED fingerprint publishes nothing and replays one NOMINAL
    GENERATION observation;
  - a changed fingerprint publishes one governed change (CREATE_PAGE /
    RESTORE_PAGE / REPLACE_DOCUMENT, plus ARCHIVE_PAGE for pages the previous
    declaration owned that are no longer produced), with the exact generated
    ownership set committed atomically with publication;
  - the source SYSTEM then reconciles its exact CATALOGUES index link before
    GENERATION/NOMINAL, so semantic failure is resumable without unsafe pages;
  - inbox captures are surfaced as a COUNT only. Pre-triage thoughts are not
    documentation and never appear on the site.

Environment:
  DOCPLANE_API                  routed front
  DOCPLANE_WORK_CATALOGUE_TOKEN named AUTOMATION bearer (never logged)

Usage: work_catalogue.py [--dry-run] [--status-json] [--metrics-file PATH]

Attended source probe (same exclusion domain as reconciliation):
  flock -n -E 75 /run/lock/docplane-work-catalogue.lock \
    work_catalogue.py --observe-source --status-json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# SECRETS-V3: the catalogue bearer is resolved through the `_FILE` secret-source contract
# (protected runtime file preferred, plaintext environment deprecated). Non-secret settings
# such as DOCPLANE_API continue to come straight from the environment.
from secret_source import read_secret  # noqa: E402

from migration.redaction import (  # noqa: E402
    DEFAULT_RULES, REDACTION_MARKER_RE, _mask_protected, _split_fences, _unmask_protected,
    braces_balanced, find_malformed_markers, redact,
)
from schema_catalogue import Client  # noqa: E402  (shared API client)
import schema_catalogue as sc  # noqa: E402

GENERATOR_NAME = "work-catalogue"
GENERATOR_VERSION = "2.1.1"
# 2: one catalogue page (work/index.md) with an anchored entry per open
# initiative and a bounded recent-activity tail, replacing page-per-initiative
# and per-queue pages. Full history is read from WORK (docplane_work_get).
PROJECTION_CONTRACT_VERSION = 2
ARTIFACT_KEY = "work-catalogue"
SOURCE_ENTITY_KIND = "SYSTEM"
SOURCE_ENTITY_KEY = "docplane-work"

_PRIORITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}
_QUEUE_STATES = ("ACTIVE", "BACKLOG", "BLOCKED", "SOAKING", "PARKED")
# Queue sections of the one catalogue page. The slug is the section heading's
# anchor (work/index.md#now) and, until contract 2, was the queue page name.
_QUEUE_PAGES = {
    "ACTIVE": ("now", "Now", "Being worked right now. The WIP limit keeps this list honest."),
    "BACKLOG": ("roadmap", "Roadmap", "Decided but not started — ranked by priority. Sprint candidates come from here."),
    "BLOCKED": ("blocked", "Blocked", "Waiting on something named. Each entry says what."),
    "SOAKING": ("soaking", "Soaking", "Done and under observation. Soak criteria reference real monitoring."),
    "PARKED": ("parked", "Parked", "Someday/maybe, each with a review date so parking is never forever."),
}
_COMPLETED_LIMIT = 20
# The catalogue is a survey, not the history. Each entry shows the most recent
# activities as one-line previews; the complete record stays in WORK.
_ACTIVITY_TAIL = 3
_ACTIVITY_PREVIEW_CHARS = 280
PAGE_PATH = "work/index.md"


def _key(fingerprint: str, verb: str, discriminator: str = "") -> str:
    suffix = f":{discriminator}" if discriminator else ""
    # The generator version is part of the mutation contract.  A contract fix
    # must not replay an abandoned or incompatible change created by an older
    # implementation for the same source-state fingerprint.
    return f"work-catalogue:{GENERATOR_VERSION}:pc{PROJECTION_CONTRACT_VERSION}:{fingerprint}:{verb}{suffix}"


def fetch_state(client: Client) -> dict[str, Any]:
    """One deterministic projection of the work domain, via the public API."""
    queues = client.call("GET", "/api/v1/work/queues")
    listing = client.call("GET", "/api/v1/initiatives?include_closed=true&limit=500")
    initiatives = listing.get("initiatives", [])
    details: dict[str, dict[str, Any]] = {}
    for initiative in initiatives:
        if initiative.get("work_state") in _QUEUE_STATES:
            details[initiative["initiative_id"]] = client.call(
                "GET", f"/api/v1/initiatives/{initiative['initiative_id']}"
            )
    return {
        "wip_limit": queues.get("wip_limit"),
        "inbox_count": queues.get("inbox", 0),
        "initiatives": initiatives,
        "details": details,
    }


_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_FENCE = re.compile(r"`{3,}|~{3,}")
_OLD_INITIATIVE_LINK = re.compile(
    r"\]\((?:\.{0,2}/)*(?:work/)?initiatives/([a-z0-9][a-z0-9_-]{0,95})\.md(?:#[^)]*)?\)"
)


# --------------------------------------------------------------------------------------------------------
# Rendering recorded WORK text safely.
#
# Every free-text field the catalogue interpolates is user-controlled and may be arbitrary technical prose.
# The finished page crosses the canonical redaction boundary (render_pages), which refuses a document with
# unbalanced braces or a malformed marker. These primitives make any recorded text representable without
# weakening that boundary, in a fixed ORDER that matters for secrets:
#
#   1. reduce      links to their text, fences dropped (previews), whitespace (one-line fields)
#   2. detect      canonical secret detection on the COMPLETE text, so a secret is replaced whole and no
#                  later step can interrupt it or leave a fragment the detectors no longer recognise
#   3. truncate    (previews) only after detection, never inside a redaction marker
#   4. neutralise  braces, "<" and ">" become HTML entities that render identically, in text that is no
#                  longer secret-bearing and never inside a marker
#
# The page-level redact() still runs over the result and remains the fail-closed backstop. Stored WORK
# records are never altered; everything here is derived.
# --------------------------------------------------------------------------------------------------------
_ENTITIES = str.maketrans({"{": "&#123;", "}": "&#125;", "<": "&lt;", ">": "&gt;"})
_BRACE_ENTITIES = str.maketrans({"{": "&#123;", "}": "&#125;"})
# The transform reads any "redacted"-shaped token (any case) it cannot parse as a marker as a malformed
# marker. Only previews of historical activity text neutralise the word (one letter becomes an entity:
# r&#101;dacted); in authored prose a genuine malformed marker stays a refusal.
_REDACTED_WORD = re.compile(r"(r)(e)(dacted)", re.IGNORECASE)


_WRAPPERS = str.maketrans({"<": " ", ">": " ", "{": " ", "}": " "})


def _mask_plain(span: str) -> str:
    """Canonical rules over text outside fences. The canonical placeholder protection skips a bare
    <angle-token> or {{mustache}}, so a secret wrapped that way would survive this stage and a later cut
    could leave part of it. Detection therefore runs on a length-preserving copy in which the four wrapper
    characters are blanks (a wrapper is never part of a secret, and blanks bound a match exactly as the
    wrapper did), and each match is replaced in the original. Documentation placeholders contain no
    detectable secret and are untouched."""
    for rule in DEFAULT_RULES:
        flat = span.translate(_WRAPPERS)
        pieces, position = [], 0
        for match in rule.pattern.finditer(flat):
            pieces += [span[position:match.start()], f"<REDACTED:{rule.marker_class}:work-catalogue>"]
            position = match.end()
        pieces.append(span[position:])
        span = "".join(pieces)
    return span


def _mask_secrets(text: str) -> str:
    """The canonical detection stage (same rules and marker form as redact()), applied to any text without
    redact()'s document-level post-conditions, so it can run before the presentation steps on text with
    unbalanced braces. Fenced spans are left to the page-level redact(), whose fail-closed fence policy must
    still decide them."""
    return "".join(span if is_code else _mask_plain(span) for is_code, span in _split_fences(text))


def _outside_markers(text: str, transform) -> str:
    """Apply ``transform`` to the text between well-formed redaction markers, which are kept verbatim."""
    out, position = [], 0
    for marker in REDACTION_MARKER_RE.finditer(text):
        out += [transform(text[position:marker.start()]), marker.group(0)]
        position = marker.end()
    out.append(transform(text[position:]))
    return "".join(out)


def _neutralise(text: str) -> str:
    """Structural entities for braces, "<" and ">" in text that is already past detection. Markers are kept
    verbatim; fenced code keeps its text and only entity-escapes braces when the block is itself unbalanced
    (a literal brace in a code block cannot be left to unbalance the page)."""
    out = []
    for is_code, span in _split_fences(text):
        if is_code:
            out.append(span if braces_balanced(span) else span.translate(_BRACE_ENTITIES))
        else:
            out.append(_outside_markers(span, lambda part: part.translate(_ENTITIES)))
    return "".join(out)


def _neutralise_word(text: str) -> str:
    return _outside_markers(text, lambda part: _REDACTED_WORD.sub(
        lambda m: f"{m.group(1)}&#{ord(m.group(2))};{m.group(3)}", part))


def _present(text: str) -> str:
    """Detect, neutralise, detect again. The second detection sees text whose "<...>" and "{{...}}" wrappers
    are now entities: the canonical rules treat a bare <angle-token> or {{mustache}} as a documentation
    placeholder and skip it, and the page-level redact() reads it once encoded, so the generated source is
    checked at the same point. After two passes every detectable secret is a marker and no later,
    purely cosmetic step can interrupt one."""
    return _mask_secrets(_neutralise(_mask_secrets(text)))


def _safe_text(text: str, *, tolerate_marker_residue: bool = False) -> str:
    """Detection and neutralisation for authored text. A genuine malformed marker in it is left untouched so
    the page-level redact() still refuses the page (fail closed); it is checked on the ORIGINAL text."""
    if not tolerate_marker_residue and find_malformed_markers(text):
        return text
    present = _present(text)
    return _neutralise_word(present) if tolerate_marker_residue else present


def _inline(value: Any) -> str:
    """A one-line field (title, reference, link fields): whitespace collapsed, then safe."""
    return _safe_text(" ".join(str(value or "").split()))


def _cell(value: Any) -> str:
    """A Markdown table cell: one safe line that cannot contain the column delimiter."""
    return _inline(value).replace("|", "&#124;")


def _first_line(text: Any) -> str:
    """The first non-blank line of free text, as the Markdown it was written in, minus fences and with
    retired per-initiative links resolved: the one-line summary shown in a queue table."""
    text = _OLD_INITIATIVE_LINK.sub(r"](#\1)", _FENCE.sub(" ", str(text or "")))
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _preview(body: Any) -> str:
    """One line of safe plain text derived from a recorded activity body (never alters the record).

    Links are reduced to their text and fences dropped: a preview must not carry recorded links forward
    (historical bodies cite page paths, including retired per-initiative pages, that stay in WORK as
    written, not as live links here). Secrets are detected on the complete text FIRST; the result is then
    cut to _ACTIVITY_PREVIEW_CHARS characters, never inside a redaction marker, and only afterwards
    neutralised, so no step can cut or interrupt a secret and entities are never split. Previews tolerate
    the word "redacted" and marker residue: they summarise historical text, which must never block
    publication.
    """
    text = _FENCE.sub(" ", _MD_LINK.sub(r"\1", str(body or "")))
    text = _mask_secrets(" ".join(text.split()))
    cut = len(text) > _ACTIVITY_PREVIEW_CHARS
    if cut:
        end = _ACTIVITY_PREVIEW_CHARS
        for marker in REDACTION_MARKER_RE.finditer(text):
            if marker.start() < end < marker.end():
                end = marker.start()
                break
        text = text[:end].rstrip()
    return _neutralise_word(_present(text)) + ("…" if cut else "")


def _prose(text: Any) -> str:
    """Initiative free text placed inside an entry (multi-line allowed).

    Leading '#' is escaped so an objective cannot open a heading that would
    break the catalogue's anchor structure, links to a retired per-initiative
    page resolve to that initiative's entry instead, an unclosed code fence is
    closed so it cannot swallow the rest of the page, and the text is made safe
    (see the ordering above).
    """
    lines = []
    for line in str(text or "").strip().splitlines():
        lines.append("\\" + line if line.lstrip().startswith("#") else line)
    body = _OLD_INITIATIVE_LINK.sub(r"](#\1)", "\n".join(lines))
    if any(line.startswith("```") for is_code, span in _split_fences(body) if not is_code
           for line in span.splitlines()):
        body += "\n```"
    return _safe_text(body)


def _bullet(label: str, value: Any) -> str:
    """A list item whose text is free prose. A prose block that opens with a code fence cannot share the
    item's first line (a fence must start its own line), so it follows the label on the next line."""
    prose = _prose(value)
    return f"- {label}:\n{prose}" if prose.startswith("```") else f"- {label}: {prose}"


def _projection(state: dict[str, Any]) -> dict[str, Any]:
    """The exact facts that render — sorted, stripped of volatile identifiers
    that do not change page content."""
    rows = []
    for initiative in sorted(state["initiatives"], key=lambda item: str(item.get("initiative_key") or "")):
        detail = state["details"].get(initiative["initiative_id"], {})
        activities = detail.get("activities", [])
        rows.append({
            "id": initiative.get("initiative_id"),
            "key": initiative.get("initiative_key"),
            "title": initiative.get("title"),
            "state": initiative.get("work_state"),
            "priority": initiative.get("priority"),
            "objective": initiative.get("objective"),
            "target_date": str(initiative.get("target_date") or ""),
            "review_due_at": str(initiative.get("review_due_at") or ""),
            "blocker_summary": initiative.get("blocker_summary"),
            "soak": {
                field: str(initiative.get(field) or "")
                for field in ("soak_started_at", "soak_review_at", "soak_success_criteria",
                              "soak_failure_conditions", "soak_monitoring_ref")
            },
            "parked": {
                "reason": initiative.get("parked_reason"),
                "review_at": str(initiative.get("parked_review_at") or ""),
                "indefinitely": bool(initiative.get("parked_indefinitely")),
            },
            "completed_at": str(initiative.get("completed_at") or ""),
            "dispositions": {
                "know": initiative.get("promotion_state"),
                "model": initiative.get("model_disposition"),
                "observe": initiative.get("observe_disposition"),
            },
            # Only what renders: the count and the previews of the newest few.
            # Stored bodies are never altered; previews are derived here.
            "activity_count": len(activities),
            "activities": [
                {"type": activity.get("activity_type"), "preview": _preview(activity.get("body")),
                 "at": str(activity.get("created_at") or "")}
                for activity in activities[-_ACTIVITY_TAIL:]
            ],
            "links": [
                {"relation": link.get("relation"), "resource_type": link.get("resource_type"),
                 "resource_id": link.get("resource_id")}
                for link in detail.get("links", [])
            ],
        })

    return {"wip_limit": state["wip_limit"], "inbox_count": state["inbox_count"], "initiatives": rows}


def fingerprint(state: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(_projection(state), sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def _required_environment(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required; refusing to fall back to another principal")
    return value


def _probe_id(value: str) -> str:
    """Return one canonical invocation identity for receipt-bound retries."""
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("probe ID must be a UUID") from exc


def resolve_source_entity(client: Client) -> dict[str, Any]:
    """Resolve the declared WORK authority without repairing MODEL state."""
    listing = client.call(
        "GET", f"/api/v1/model/entities?entity_kind={SOURCE_ENTITY_KIND}&limit=1000"
    )
    matches = [
        entity for entity in listing.get("entities", [])
        if entity.get("entity_key") == SOURCE_ENTITY_KEY
    ]
    if len(matches) != 1:
        raise RuntimeError(
            f"expected exactly one {SOURCE_ENTITY_KIND} {SOURCE_ENTITY_KEY} source entity; "
            f"found {len(matches)}"
        )
    return matches[0]


def _record_source_observation(
    client: Client,
    *,
    source: dict[str, Any],
    probe_id: str,
    outcome: str,
    source_fingerprint: str | None = None,
    failure_stage: str | None = None,
    error_class: str | None = None,
) -> dict[str, Any]:
    payload = {"probe": "work-catalogue-source"}
    if failure_stage is not None:
        payload.update({"stage": failure_stage, "error_class": error_class})
    observation = {
        "subject_entity_id": source["entity_id"],
        "observation_kind": "FRESHNESS_CHECK",
        "outcome": outcome,
        "summary": (
            "Observed authoritative WORK state for work-catalogue"
            if outcome == "NOMINAL"
            else f"Work-catalogue source observation failed during {failure_stage}"
        ),
        "payload": payload,
        "idempotency_key": f"work-catalogue:source-probe:{probe_id}:observation",
    }
    if source_fingerprint is not None:
        observation["source_fingerprint"] = source_fingerprint
    response = client.call(
        "POST",
        "/api/v1/observations",
        {"observations": [observation]},
        f"work-catalogue:source-probe:{probe_id}:batch",
    )
    receipt = (response.get("recorded") or [{}])[0]
    return {
        "probe_id": probe_id,
        "source_entity": {
            "entity_id": source["entity_id"],
            "entity_kind": source.get("entity_kind", SOURCE_ENTITY_KIND),
            "entity_key": source.get("entity_key", SOURCE_ENTITY_KEY),
        },
        "source_fingerprint": source_fingerprint,
        "observation_id": receipt.get("observation_id"),
        "outcome": outcome,
    }


def observe_source(client: Client, probe_id: str) -> tuple[dict[str, Any], bool]:
    """Observe WORK only; the sole permitted write is OBSERVE evidence."""
    source = resolve_source_entity(client)
    try:
        state = fetch_state(client)
    except Exception as exc:
        return _record_source_observation(
            client,
            source=source,
            probe_id=probe_id,
            outcome="FAILED",
            failure_stage="FETCH_WORK_STATE",
            error_class=type(exc).__name__,
        ), False
    try:
        source_fingerprint = fingerprint(state)
    except Exception as exc:
        return _record_source_observation(
            client,
            source=source,
            probe_id=probe_id,
            outcome="FAILED",
            failure_stage="CANONICALIZE_SOURCE",
            error_class=type(exc).__name__,
        ), False
    return _record_source_observation(
        client,
        source=source,
        probe_id=probe_id,
        outcome="NOMINAL",
        source_fingerprint=source_fingerprint,
    ), True


def _write_metrics(path: str, *, drift: bool, success: bool) -> None:
    """This artifact's projection status. The writer is shared (schema_catalogue), so the
    series and their alerts stay identical across every generated projection."""
    sc.write_projection_metrics(path, artifact=ARTIFACT_KEY, drift=drift, success=success)


def _by_state(projection: dict[str, Any], work_state: str) -> list[dict[str, Any]]:
    rows = [row for row in projection["initiatives"] if row["state"] == work_state]
    return sorted(rows, key=lambda row: (_PRIORITY_ORDER.get(row["priority"], 9), str(row["key"])))


def _footer(fp: str) -> list[str]:
    return [
        "",
        "---",
        "",
        f"*Generated by {GENERATOR_NAME} v{GENERATOR_VERSION} · work-state fingerprint "
        f"`{fp[:16]}` · read-only rendering — [act on this in the dashboard](/dashboard/#work).*",
        "",
    ]


def _row_line(row: dict[str, Any]) -> str:
    extras = []
    if row.get("target_date"):
        extras.append(f"target {row['target_date'][:10]}")
    if row.get("review_due_at"):
        extras.append(f"review {row['review_due_at'][:10]}")
    meta = f" · {' · '.join(extras)}" if extras else ""
    objective = _cell(_first_line(row.get("objective")))
    return f"| [{row['key']}](#{row['key']}) | {_cell(row['title'])} | {row['priority']} | {objective}{meta} |"


def _entry(row: dict[str, Any]) -> list[str]:
    """One open initiative. The heading is the bare key, so its anchor is the
    key itself: work/index.md#<initiative_key> is the stable reference."""
    lines = [
        f"### {row['key']}",
        "",
        f"**{_inline(row['title'])}** · {row['state']} · priority {row['priority']}",
        "",
        f"- ID: `{row['id']}`",
    ]
    if row.get("target_date"):
        lines += [f"- Target: {row['target_date'][:10]}"]
    if row.get("review_due_at"):
        lines += [f"- Review due: {row['review_due_at'][:10]}"]
    if row.get("blocker_summary"):
        lines += [_bullet("Blocked on", row["blocker_summary"])]
    soak = row.get("soak") or {}
    if row["state"] == "SOAKING":
        if soak.get("soak_started_at"):
            lines += [f"- Soaking since {soak['soak_started_at'][:10]}, review {str(soak.get('soak_review_at') or '')[:10]}"]
        if soak.get("soak_monitoring_ref"):
            lines += [f"- Watched by: `{_inline(soak['soak_monitoring_ref']).replace('`', chr(39))}`"]
        if soak.get("soak_success_criteria"):
            lines += [_bullet("Success", soak["soak_success_criteria"])]
        if soak.get("soak_failure_conditions"):
            lines += [_bullet("Failure", soak["soak_failure_conditions"])]
    if row["state"] == "PARKED":
        parked = row["parked"]
        when = "indefinitely" if parked.get("indefinitely") else f"review {str(parked.get('review_at') or '')[:10]}"
        label = f"Parked ({when})"
        lines += [_bullet(label, parked["reason"]) if parked.get("reason") else f"- {label}"]
    for link in row.get("links") or []:
        lines += [f"- Linked: {_inline(link['relation'])} → {_inline(link['resource_type'])} "
                  f"`{_inline(link['resource_id']).replace('`', chr(39))}`"]
    if row.get("objective"):
        lines += ["", _prose(row["objective"])]
    count = row.get("activity_count", 0)
    if count:
        shown = len(row["activities"])
        lines += ["", f"Activity: {count} recorded" + (f", latest {shown}:" if shown else ".")]
        lines += [f"- {activity['at'][:10]} · {activity['type']}: {activity['preview']}"
                  for activity in row["activities"]]
    return lines + [""]


def _queue_section(projection: dict[str, Any], work_state: str) -> list[str]:
    _slug, label, blurb = _QUEUE_PAGES[work_state]
    rows = _by_state(projection, work_state)
    lines = [f"## {label}", "", blurb, ""]
    if work_state == "ACTIVE" and projection.get("wip_limit"):
        lines += [f"WIP limit: **{len(rows)}/{projection['wip_limit']}**.", ""]
    if not rows:
        return lines + ["Nothing here right now.", ""]
    lines += ["| Initiative | Title | Priority | Objective |", "|---|---|---|---|"]
    lines += [_row_line(row) for row in rows]
    lines += [""]
    for row in rows:
        lines += _entry(row)
    return lines


def _completed_section(projection: dict[str, Any]) -> list[str]:
    rows = sorted(
        (row for row in projection["initiatives"] if row["state"] == "COMPLETE"),
        key=lambda row: str(row.get("completed_at") or ""),
        reverse=True,
    )[:_COMPLETED_LIMIT]
    lines = ["## Recently completed", ""]
    if not rows:
        return lines + ["Nothing completed yet.", ""]
    lines += ["| Initiative | Title | Completed | know / model / observe |", "|---|---|---|---|"]
    for row in rows:
        dispositions = row["dispositions"]
        gate = " / ".join(str(dispositions.get(domain) or "—") for domain in ("know", "model", "observe"))
        lines += [f"| {row['key']} | {_cell(row['title'])} | {str(row.get('completed_at') or '')[:10]} | {gate} |"]
    return lines + ["", "The three-column gate shows each closure disposition — a `DEFERRED` is a visible gap, not a pass.", ""]


def _catalogue_page(projection: dict[str, Any], fp: str) -> dict[str, str]:
    counts = {state: len(_by_state(projection, state)) for state in _QUEUE_STATES}
    completed = [row for row in projection["initiatives"] if row["state"] == "COMPLETE"]
    lines = [
        "# Work",
        "",
        "The work domain, rendered for browsing: what is moving, what is decided,",
        "what is waiting, and what is under observation. Everything here is",
        "generated from live initiative state — to capture, triage or transition,",
        "use the [dashboard](/dashboard/#work).",
        "",
        "Each open initiative has one entry below, anchored by its key",
        "(`work/index.md#<initiative_key>`), showing its latest activity only. The",
        "complete activity history is the WORK record: read it with the MCP tool",
        "`docplane_work_get` using the entry's ID, or in the dashboard.",
        "",
        "| Queue | Count |",
        "|---|---|",
        f"| [Now](#now) | {counts['ACTIVE']}" + (f" / WIP {projection['wip_limit']}" if projection.get("wip_limit") else "") + " |",
        f"| [Roadmap](#roadmap) | {counts['BACKLOG']} |",
        f"| [Blocked](#blocked) | {counts['BLOCKED']} |",
        f"| [Soaking](#soaking) | {counts['SOAKING']} |",
        f"| [Parked](#parked) | {counts['PARKED']} |",
        f"| [Recently completed](#recently-completed) | {min(len(completed), _COMPLETED_LIMIT)} |",
        "",
        f"Inbox: **{projection['inbox_count']}** untriaged capture(s) — triage happens in the dashboard;",
        "pre-triage thoughts are deliberately not published here.",
        "",
    ]
    for work_state in _QUEUE_STATES:
        lines += _queue_section(projection, work_state)
    lines += _completed_section(projection)
    return {
        "path": PAGE_PATH,
        "title": "Work",
        "nav_path": "Work/Overview",
        "content": "\n".join(lines + _footer(fp)[1:]),
    }


def _render_pages_unredacted(state: dict[str, Any], fp: str) -> list[dict[str, str]]:
    return [_catalogue_page(_projection(state), fp)]


def render_pages(state: dict[str, Any], fp: str) -> list[dict[str, str]]:
    """Render every page, then cross the canonical redaction boundary as a set."""
    pages = _render_pages_unredacted(state, fp)
    for page in pages:
        page["content"] = redact(page["content"], label="work-catalogue").sanitised
    return pages


def desired_page_paths(state: dict[str, Any]) -> list[str]:
    """Return the deterministic target set without rendering page content.

    Contract 2 owns exactly one page, independent of how many initiatives are
    open: initiative creation never changes DocPlane page cardinality.
    """
    return [PAGE_PATH]


def ensure_source_entity(client: Client, fp: str) -> str:
    listing = client.call("GET", f"/api/v1/model/entities?entity_kind={SOURCE_ENTITY_KIND}&limit=1000")
    for entity in listing.get("entities", []):
        if entity["entity_key"] == SOURCE_ENTITY_KEY:
            return entity["entity_id"]
    created = client.call(
        "POST", "/api/v1/model/entities",
        {
            "entity_kind": SOURCE_ENTITY_KIND,
            "entity_key": SOURCE_ENTITY_KEY,
            "display_name": "DocPlane work domain",
            "attributes": {"description": "Source of the generated work catalogue"},
        },
        _key(fp, "source-entity"),
    )
    return created["entity_id"]


def work_catalogues_mappings(source_entity_id: str, page_ids: dict[str, str]) -> dict[str, list[str]]:
    """The work domain has one semantic catalogue root, independent of queue pages."""
    return {source_entity_id: [page_ids[PAGE_PATH]]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="render and report; perform no writes")
    parser.add_argument(
        "--observe-source", action="store_true",
        help="read WORK and record one FRESHNESS_CHECK; never generate or reconcile",
    )
    parser.add_argument(
        "--probe-id", type=_probe_id,
        help="UUID invocation identity for an exact idempotent source-probe retry",
    )
    parser.add_argument(
        "--status-json", action="store_true",
        help="emit machine-readable status or source-probe receipt output",
    )
    parser.add_argument("--metrics-file", help="atomically write projection status in Prometheus textfile format")
    parser.add_argument("--reconcile-success", choices=("0", "1"), default="1", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.probe_id and not args.observe_source:
        parser.error("--probe-id requires --observe-source")
    if args.observe_source and (args.dry_run or args.metrics_file or args.reconcile_success != "1"):
        parser.error("--observe-source cannot generate, reconcile, or write metrics")

    # DOCPLANE_API is non-secret configuration; the bearer goes through the SECRETS-V3
    # `_FILE` contract so a materialization failure can never silently fall back to a legacy
    # plaintext environment value.
    client = Client(
        _required_environment("DOCPLANE_API"),
        read_secret("DOCPLANE_WORK_CATALOGUE_TOKEN"),
    )
    if args.observe_source:
        probe_id = args.probe_id or str(uuid4())
        try:
            result, succeeded = observe_source(client, probe_id)
        except Exception as exc:
            # OBSERVE payloads never receive uncontrolled exception text. The
            # attended caller gets only a bounded local failure classification.
            print(
                json.dumps({"probe_id": probe_id, "outcome": "FAILED", "error_class": type(exc).__name__}, sort_keys=True),
                file=sys.stderr,
            )
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0 if succeeded else 1

    state = fetch_state(client)
    fp = fingerprint(state)
    # The status/metrics probe needs the fingerprint only. Rendering every page
    # first would double the per-tick cost of a 15-minute timer for output it
    # discards.
    if args.status_json or args.metrics_file:
        artifact = sc.current_artifact(client, ARTIFACT_KEY)
        published = sc.last_generation_fingerprint(client, artifact["artifact_id"]) if artifact else None
        drift = (
            artifact is None
            or published != fp
            or needs_reconciliation(artifact, desired_page_paths(state))
        )
        status = {
            "artifact_key": ARTIFACT_KEY,
            "artifact_id": artifact.get("artifact_id") if artifact else None,
            "live_fingerprint": fp,
            "published_fingerprint": published,
            "drift": drift,
            "reconcile_success": args.reconcile_success == "1",
        }
        if args.metrics_file:
            _write_metrics(args.metrics_file, drift=drift, success=args.reconcile_success == "1")
        if args.status_json:
            print(json.dumps(status, sort_keys=True))
        return 0

    pages = render_pages(state, fp)
    open_count = sum(1 for row in state["initiatives"] if row.get("work_state") in _QUEUE_STATES)
    print(f"work fingerprint {fp[:16]} — {open_count} open initiative(s), {len(pages)} page(s)")
    if args.dry_run:
        for page in pages:
            print(f"DRY-RUN would publish {page['path']} ({len(page['content'])} bytes)")
        return 0

    source_id = ensure_source_entity(client, fp)
    artifact = sc.current_artifact(client, ARTIFACT_KEY)

    def observe_generation(current: dict[str, Any]) -> None:
        client.call(
            "POST", "/api/v1/observations",
            {
                "observations": [
                    {
                        "subject_artifact_id": current["artifact_id"],
                        "observation_kind": "GENERATION",
                        "outcome": "NOMINAL",
                        "source_fingerprint": fp,
                        "summary": f"Rendered the work catalogue: {open_count} open initiative(s)",
                        "idempotency_key": _key(fp, "generation"),
                    }
                ]
            },
            _key(fp, "observation-batch"),
        )

    desired_paths = sorted(page["path"] for page in pages)
    previous = sc.last_generation_fingerprint(client, artifact["artifact_id"]) if artifact else None
    if (
        artifact is not None
        and previous == fp
        and not needs_reconciliation(artifact, desired_paths)
    ):
        page_ids = sc.page_ids_for_paths(client, desired_paths)
        sc.reconcile_catalogues(
            client,
            work_catalogues_mappings(source_id, page_ids),
            key_prefix=_key(fp, "semantic"),
        )
        observe_generation(artifact)
        print(f"UNCHANGED {fp[:16]} — nothing to regenerate")
        return 0

    def lookup(path: str) -> dict[str, Any] | None:
        # Paths remain unique when archived.  Include archived rows so a
        # closed -> reopened initiative restores its protected generated page
        # instead of attempting a duplicate CREATE_PAGE.
        found = client.call("GET", f"/api/v1/pages?path={path}&status=all").get("pages", [])
        return found[0] if found else None

    operations = []
    page_ids: dict[str, str] = {}
    for page in pages:
        current = lookup(page["path"])
        if current is None:
            resource_id = str(uuid4())
            page_ids[page["path"]] = resource_id
            operations.append(("CREATE_PAGE", None, None, {**page, "resource_id": resource_id}))
        else:
            page_ids[page["path"]] = current["resource_id"]
            if current.get("status") == "archived":
                operations.append(("RESTORE_PAGE", current["resource_id"], current["revision"], page))
            operations.append(("REPLACE_DOCUMENT", current["resource_id"], current["revision"], page))
    # Initiative pages the previous declaration owned but that no longer
    # render (initiative closed or renamed) are archived in the same change.
    stale_paths = sorted(set((artifact or {}).get("target_page_paths") or []) - set(desired_paths))
    for path in stale_paths:
        current = lookup(path)
        if current is not None and current.get("status") != "archived":
            operations.append(("ARCHIVE_PAGE", current["resource_id"], current["revision"], {"path": path}))

    if artifact is None:
        artifact = client.call(
            "POST", "/api/v1/model/artifacts",
            {
                "artifact_key": ARTIFACT_KEY, "generator_name": GENERATOR_NAME,
                "generator_version": GENERATOR_VERSION,
                "projection_contract_version": PROJECTION_CONTRACT_VERSION,
                "source_entity_id": source_id, "redaction_policy": "canonical",
                "target_page_resource_ids": [], "target_page_paths": [],
            },
            _key(fp, "artifact-empty"),
        )

    if previous == fp and sorted(artifact.get("target_page_paths") or []) == desired_paths:
        if artifact.get("projection_contract_version", 1) != PROJECTION_CONTRACT_VERSION:
            pass
        elif artifact.get("generator_version") != GENERATOR_VERSION:
            updated = client.call(
                "PUT", f"/api/v1/model/artifacts/{artifact['artifact_id']}/targets",
                {
                    "expected_version": artifact["version"],
                    "target_page_resource_ids": [page_ids[path] for path in desired_paths],
                    "target_page_paths": desired_paths,
                    "generator_version": GENERATOR_VERSION,
                },
                _key(fp, "artifact-attribution"),
            )
            artifact = updated["artifact"]
            sc.reconcile_catalogues(
                client,
                work_catalogues_mappings(source_id, page_ids),
                key_prefix=_key(fp, "semantic"),
            )
            observe_generation(artifact)
            print(f"UNCHANGED {fp[:16]} — updated generator attribution only")
            return 0
        else:
            sc.reconcile_catalogues(
                client,
                work_catalogues_mappings(source_id, page_ids),
                key_prefix=_key(fp, "semantic"),
            )
            observe_generation(artifact)
            print(f"UNCHANGED {fp[:16]} — nothing to regenerate")
            return 0

    # IDs and display paths are parallel exact-set fields; preserve their
    # correspondence rather than sorting UUIDs independently of paths.
    target_ids = [page_ids[path] for path in desired_paths]
    if needs_succession(artifact):
        ownership_plan = {
            "mode": "SUCCESSOR", "predecessor_id": artifact["artifact_id"],
            "expected_version": artifact["version"],
            "target_page_resource_ids": target_ids, "target_page_paths": desired_paths,
            "generator_version": GENERATOR_VERSION,
            "successor": {
                "artifact_key": ARTIFACT_KEY, "generator_name": GENERATOR_NAME,
                "generator_version": GENERATOR_VERSION,
                "projection_contract_version": PROJECTION_CONTRACT_VERSION,
                "config_hash": artifact.get("config_hash"),
                "source_entity_id": artifact["source_entity_id"],
                "redaction_policy": artifact.get("redaction_policy", "canonical"),
                "target_page_resource_ids": target_ids, "target_page_paths": desired_paths,
            },
        }
    else:
        ownership_plan = {
            "mode": "IN_PLACE", "artifact_id": artifact["artifact_id"],
            "expected_version": artifact["version"],
            "target_page_resource_ids": target_ids, "target_page_paths": desired_paths,
            "generator_version": GENERATOR_VERSION,
        }

    change = client.call(
        "POST", "/api/v1/changes",
        {
            "title": f"Work catalogue regeneration {fp[:16]}",
            "purpose": f"Fingerprint-bound regeneration by the work-catalogue generator; work-state fingerprint {fp}.",
            "workspace_key": "reference",
            "generated_ownership_plan": ownership_plan,
        },
        _key(fp, "change"),
    )
    change_id = change["change_id"]
    for operation_type, resource_id, revision, page in operations:
        request: dict[str, Any] = {"operation_type": operation_type, "payload": {}}
        if operation_type in {"CREATE_PAGE", "REPLACE_DOCUMENT"}:
            request["payload"] = {
                "path": page["path"], "title": page["title"], "nav_path": page["nav_path"],
                "content": page["content"], "knowledge_class": "REFERENCE",
            }
            if operation_type == "CREATE_PAGE":
                request["payload"]["resource_id"] = page["resource_id"]
        if resource_id:
            request["page_resource_id"] = resource_id
            request["expected_revision"] = revision
        # RESTORE_PAGE and REPLACE_DOCUMENT intentionally target the same path
        # in one atomic publication.  Operation type therefore belongs in the
        # idempotency discriminator.
        client.call(
            "POST", f"/api/v1/changes/{change_id}/operations", request,
            _key(fp, "operation", f"{operation_type}:{page['path']}"),
        )
    client.call("POST", f"/api/v1/changes/{change_id}/validate", {}, _key(fp, "validate"))
    receipt = client.call("POST", f"/api/v1/changes/{change_id}/publish", {}, _key(fp, "publish"))
    deployment = (receipt.get("publication_receipt") or receipt).get("deployment", {})
    if deployment.get("status") not in {"COMPLETED", None}:
        raise RuntimeError(f"publication deployment reported {deployment.get('status')}")

    artifact = sc.current_artifact(client, ARTIFACT_KEY)
    if artifact is None:
        raise RuntimeError("publication committed without an active generated-artifact owner")
    sc.reconcile_catalogues(
        client,
        work_catalogues_mappings(source_id, page_ids),
        key_prefix=_key(fp, "semantic"),
    )
    observe_generation(artifact)
    print(f"PUBLISHED {len(pages)} page(s), archived {len(stale_paths)} stale path(s), fingerprint {fp[:16]}")
    return 0


def needs_succession(artifact: dict[str, Any]) -> bool:
    """Only projection-contract identity, never membership/build attribution."""
    return artifact.get("projection_contract_version", 1) != PROJECTION_CONTRACT_VERSION


def needs_reconciliation(artifact: dict[str, Any], desired_paths: list[str]) -> bool:
    return (
        needs_succession(artifact)
        or sorted(artifact.get("target_page_paths") or []) != sorted(desired_paths)
        or artifact.get("generator_version") != GENERATOR_VERSION
    )


if __name__ == "__main__":
    sys.exit(main())
