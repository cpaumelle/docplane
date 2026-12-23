"""#112: what the generated site does with an archived page, across successive real releases.

The original concern was stale HTML surviving archival. The generator builds clean staging output and promotes it
with ``rsync --delete``; these tests pin that behaviour against a real mkdocs build in the shipped split-config
layout, over a full archive -> restore -> archive cycle, so a renderer change is only ever made against a
demonstrated failure. Synthetic pages, temporary directories, no database.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app import generator

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(shutil.which("mkdocs") is None, reason="mkdocs not installed")
TOKEN = "archivedtokenzx9"


def _page(path: str, nav: str, body: str = "body") -> dict:
    return {"path": path, "nav_path": nav, "title": path, "content": f"# {path}\n\n{body}\n", "version": 1, "status": "active"}


A = _page("ref/alpha.md", "Ref/Alpha", TOKEN)
B = _page("ref/beta.md", "Ref/Beta", "other body")
HOME = _page("index.md", "Home")


@pytest.fixture
def site(tmp_path, monkeypatch):
    base, config, content = tmp_path / "app-mkdocs", tmp_path / "data-mkdocs", tmp_path / "data-docs"
    shutil.copytree(ROOT / "mkdocs", base)
    config.mkdir(); content.mkdir()
    out = tmp_path / "site"
    monkeypatch.setattr(generator, "MKDOCS_YML", base / "mkdocs.yml")
    monkeypatch.setattr(generator, "MKDOCS_CONFIG_DIR", config)
    monkeypatch.setattr(generator, "MKDOCS_NAV_YML", config / "mkdocs.nav.yml")
    monkeypatch.setattr(generator, "DOCS_CONTENT_DIR", content)
    monkeypatch.setattr(generator, "MANIFEST_PATH", content / ".docplane-manifest.json")
    monkeypatch.setattr(generator, "STAGING_SITE_DIR", tmp_path / "staging")
    monkeypatch.setattr(generator, "SITE_DIR", out)
    return out, content


def _routes(out: Path) -> set[str]:
    return {p.relative_to(out).as_posix() for p in out.rglob("index.html") if p.relative_to(out).as_posix().startswith("ref/")}


def _mentions(out: Path, needle: str) -> list[str]:
    return [p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file() and needle in p.read_text(errors="ignore")]


def test_archived_page_leaves_no_html_source_or_search_text_after_the_next_release(site):
    out, content = site
    generator.run([HOME, A, B])
    assert _routes(out) == {"ref/alpha/index.html", "ref/beta/index.html"} and _mentions(out, TOKEN)
    generator.run([HOME, B])                                   # A archived: only active pages are released
    assert _routes(out) == {"ref/beta/index.html"}
    assert _mentions(out, TOKEN) == []                         # not in any page, nav, or search index file
    assert not (content / "ref" / "alpha.md").exists()


def test_archive_restore_archive_across_successive_releases_is_clean_each_time(site):
    out, _ = site
    for pages, expected in (([HOME, A, B], 2), ([HOME, B], 1), ([HOME, B], 1), ([HOME, A, B], 2), ([HOME, B], 1)):
        generator.run(pages)
        assert len(_routes(out)) == expected
        assert bool(_mentions(out, TOKEN)) == (expected == 2)


def test_an_old_url_is_absent_without_a_successor_redirect_and_served_with_one(site):
    out, _ = site
    generator.run([HOME, A, B])
    generator.run([HOME, B])
    assert not (out / "ref" / "alpha" / "index.html").exists()             # no automatic redirect or tombstone
    generator.run([HOME, B], redirects={"ref/alpha.md": "ref/beta.md"})
    redirect = (out / "ref" / "alpha" / "index.html")
    assert redirect.is_file() and "../beta/" in redirect.read_text()        # explicit successor only
    generator.run([HOME, B])                                                 # redirect removed: route disappears again
    assert not redirect.exists()


def test_a_redirect_over_an_active_page_is_still_refused_after_restore(site):
    out, _ = site
    with pytest.raises(Exception):
        generator.run([HOME, A, B], redirects={"ref/alpha.md": "ref/beta.md"})


def test_navigation_is_built_from_active_pages_only():
    nav = repr(generator.build_nav([HOME, B]))
    assert "Beta" in nav and "Alpha" not in nav
