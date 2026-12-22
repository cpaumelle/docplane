#!/usr/bin/env python3
"""Render a representative page with the repository's own MkDocs configuration and check the output.

    python mkdocs_render_probe.py [<repository-root>]

Covers the markdown extensions the site depends on: pymdownx.superfences with the mermaid custom fence
(a python/name tag), pymdownx.details, pymdownx.tabbed (alternate style), admonitions, tables, codehilite and toc.
Needs the docs-api dependencies installed. Exit 0 only when every expected structure is present.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PAGE = """# Probe

```mermaid
graph TD
  A --> B
```

??? note "Folded"
    Hidden body.

=== "One"
    First tab body.

=== "Two"
    Second tab body.

```python
print("highlighted")
```

!!! warning
    Admonition body.

| a | b |
|---|---|
| 1 | 2 |
"""

EXPECTED = {
    "mermaid fence": 'class="mermaid"',
    "details": "<details",
    "tabbed (alternate style)": 'class="tabbed-set tabbed-alternate"',
    "second tab": "Second tab body.",
    "code block": "highlighted",
    "admonition": 'class="admonition warning"',
    "table": "<table>",
    "toc permalink": "headerlink",
}


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch) / "mkdocs"
        shutil.copytree(root / "mkdocs", work, ignore=shutil.ignore_patterns("*.conf"))
        docs = work / "docs"
        docs.mkdir()
        (docs / "index.md").write_text(PAGE)
        site = Path(scratch) / "site"
        build = subprocess.run(
            ["mkdocs", "build", "--config-file", str(work / "mkdocs.yml"), "--site-dir", str(site), "--clean"],
            capture_output=True, text=True, check=False)
        if build.returncode != 0:
            print(build.stdout[-1500:], build.stderr[-1500:])
            print("mkdocs build failed")
            return 1
        html = (site / "index.html").read_text()
    missing = [label for label, needle in EXPECTED.items() if needle not in html]
    for label in missing:
        print(f"missing in rendered page: {label}")
    print(f"{len(EXPECTED) - len(missing)}/{len(EXPECTED)} expected structures present")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
