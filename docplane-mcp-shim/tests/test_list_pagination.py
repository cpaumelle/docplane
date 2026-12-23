"""The shim's `list` tool must see the whole corpus before it applies path_prefix (#56)."""
import importlib.util
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

HERE = Path(__file__).resolve().parent.parent
os.environ.setdefault("DOCPLANE_AUDIT_LOG", os.devnull)


def load():
    spec = importlib.util.spec_from_file_location("shim_list", HERE / "docplane_mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Paged:
    principal_id = "synthetic"

    def __init__(self, batches, advance=True, total=None):
        self.batches, self.advance, self.total = batches, advance, total
        self.calls = []

    def request(self, method, path, body=None):
        self.calls.append(path)
        query = parse_qs(urlsplit(path).query)
        index = int(query["cursor"][0][1:]) if "cursor" in query else 0
        last = index == len(self.batches) - 1
        return 200, {
            "pages": self.batches[index], "count": len(self.batches[index]),
            "total": self.total if self.total is not None else sum(map(len, self.batches)),
            "truncated": not last,
            "next_cursor": None if last else ("c%d" % (index + 1) if self.advance else "c0"),
        }, 10


def page(path):
    return {"path": path, "title": path, "resource_id": path, "status": "active"}


@pytest.fixture
def mod():
    return load()


def test_prefix_listing_walks_the_whole_corpus_with_filters_repeated(mod):
    mod.CLIENT = Paged([[page("a/%d.md" % n) for n in range(2000)], [page("b/%d.md" % n) for n in range(2000)],
                        [page("b/x%d.md" % n) for n in range(10)]])
    payload, status, n, _ = mod.tool_docplane_list({"path_prefix": "b/", "status": "active", "workspace_key": "reference", "limit": 5000})
    assert len(mod.CLIENT.calls) == 3
    for call in mod.CLIENT.calls:
        query = parse_qs(urlsplit(call).query)
        assert query["status"] == ["active"] and query["workspace_key"] == ["reference"] and query["limit"] == ["2000"]
    assert payload["considered"] == 4010 and payload["matched"] == 2010
    assert "warning" not in payload, "the whole corpus was seen"


def test_prefix_listing_refuses_a_cursor_that_does_not_advance(mod):
    mod.CLIENT = Paged([[page("a/1.md")], [page("a/2.md")], [page("a/3.md")]], advance=False)
    with pytest.raises(mod.DocPlaneError, match="did not advance"):
        mod.tool_docplane_list({"path_prefix": "a/"})
    assert len(mod.CLIENT.calls) <= 3


def test_prefix_listing_is_bounded(mod):
    class Endless(Paged):
        def request(self, method, path, body=None):
            self.calls.append(path)
            k = len(self.calls)
            return 200, {"pages": [page("a/%d.md" % k)], "total": 10**6, "truncated": True, "next_cursor": "c%d" % k}, 10

    mod.CLIENT = Endless([[]])
    with pytest.raises(mod.DocPlaneError, match="exceeds"):
        mod.tool_docplane_list({"path_prefix": "a/"})
    assert len(mod.CLIENT.calls) == mod.LIST_MAX_REQUESTS


def test_listing_without_a_prefix_stays_a_single_request(mod):
    mod.CLIENT = Paged([[page("a/1.md")], [page("a/2.md")]])
    payload, *_ = mod.tool_docplane_list({"limit": 1})
    assert len(mod.CLIENT.calls) == 1 and payload["count"] == 1
