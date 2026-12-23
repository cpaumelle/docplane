"""knowledge_class_suggest must classify the whole inventory or refuse (#56)."""
import importlib.util
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("knowledge_class_suggest_under_test", SCRIPTS / "knowledge_class_suggest.py")
suggest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suggest)


class FakeClient:
    def __init__(self, batches, advance=True):
        self.batches, self.advance, self.calls = batches, advance, []

    def call(self, method, path):
        self.calls.append(path)
        parts = urlsplit(path)
        if parts.path != "/api/v1/pages":
            return {"content": "# body"}
        query = parse_qs(parts.query)
        index = int(query["cursor"][0][1:]) if "cursor" in query else 0
        last = index == len(self.batches) - 1
        return {"pages": [dict(p) for p in self.batches[index]], "truncated": not last,
                "next_cursor": None if last else ("c%d" % (index + 1) if self.advance else "c0")}


def batch(prefix, n):
    return [{"resource_id": "%s%d" % (prefix, i), "path": "%s/%d.md" % (prefix, i), "title": "t"} for i in range(n)]


def test_every_page_is_collected_and_the_filter_repeats():
    client = FakeClient([batch("a", 3), batch("b", 3), batch("c", 1)])
    pages = suggest._pages_from_api(client)
    assert len(pages) == 7 and all(p["content"] == "# body" for p in pages)
    listings = [c for c in client.calls if c.startswith("/api/v1/pages?")]
    assert len(listings) == 3 and all("status=active" in c and "limit=2000" in c for c in listings)


def test_a_cursor_that_does_not_advance_stops_the_run():
    with pytest.raises(SystemExit, match="did not advance"):
        suggest._pages_from_api(FakeClient([batch("a", 1), batch("b", 1), batch("c", 1)], advance=False))
