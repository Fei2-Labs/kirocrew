#!/usr/bin/env python3
"""Verify every built wheel ships the dashboard SPA.

``setup.py`` copies ``src/kiro_crew/static/dist`` into the wheel and only warns
when it is absent, so a release lane that forgets to stage the frontend still
builds a valid wheel: it simply ships no dashboard, and the gateway serves no
web UI. ``build.yml`` and ``build-wheel.yml`` stage the frontend before the
build; this gate inspects the built wheel itself, so the lane that assembles it
cannot silently publish a dashboard-less release.

Each wheel must carry:

- a non-empty ``kiro_crew/static/dist/index.html``;
- at least one non-empty file under ``kiro_crew/static/dist/assets/``;
- every local script or stylesheet ``index.html`` references, under the same
  prefix. External URLs, data URLs and anchors are ignored. References may be
  relative, root-absolute, or prefixed with Vite's build base path
  (``<base>assets/...``).

Only ``index.html`` is read; every other size comes from the archive's central
directory. Nothing is extracted.
Usage: ``python scripts/verify_wheel_dashboard.py [dist-dir]`` (default
``dist``). Exits 1 listing every failure, 2 when the directory holds no wheel.
"""

from __future__ import annotations

import pathlib
import posixpath
import sys
import urllib.parse
import zipfile
from html.parser import HTMLParser

DIST_PREFIX = "kiro_crew/static/dist/"
INDEX_MEMBER = DIST_PREFIX + "index.html"
ASSETS_PREFIX = DIST_PREFIX + "assets/"


class _LocalRefs(HTMLParser):
    """Collect every script and stylesheet URL in the built shell."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "script":
            value = attributes.get("src")
            if value:
                self.refs.append(value)
        elif tag == "link":
            rel = (attributes.get("rel") or "").lower().split()
            href = attributes.get("href")
            if href and ("stylesheet" in rel or "modulepreload" in rel):
                self.refs.append(href)


def _local_path(ref: str) -> str | None:
    """Return the dist-relative path *ref* names, or None when it is not local."""
    ref = ref.strip()
    if not ref or ref.startswith("#"):
        return None
    parts = urllib.parse.urlsplit(ref)
    if parts.scheme or parts.netloc:
        return None
    path = urllib.parse.unquote(parts.path)
    if not path:
        return None
    relative = posixpath.normpath(path.lstrip("/"))
    return None if relative == "." else relative


def _candidates(relative: str) -> list[str]:
    """Return the path as written, then any suffixes after a base-prefixed assets/."""
    candidates = [relative]
    start = 0
    while True:
        marker = relative.find("assets/", start)
        if marker < 0:
            break
        if marker:
            candidates.append(relative[marker:])
        start = marker + 1
    return candidates


def _in_wheel(relative: str, files: set[str]) -> bool:
    return any(DIST_PREFIX + path in files for path in _candidates(relative))


def problems(wheel: pathlib.Path) -> list[str]:
    """Return every dashboard gap in *wheel*, empty when it is complete."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            infos = [info for info in archive.infolist() if not info.is_dir()]
            files = {info.filename for info in infos}
            sizes = {info.filename: info.file_size for info in infos}
            index_html = (
                archive.read(INDEX_MEMBER).decode("utf-8", "replace")
                if INDEX_MEMBER in files
                else None
            )
    except zipfile.BadZipFile as exc:
        return [f"{wheel.name}: not a readable wheel ({exc})"]
    gaps: list[str] = []
    if index_html is None:
        gaps.append(f"{wheel.name}: missing {INDEX_MEMBER}")
    elif not index_html.strip():
        gaps.append(f"{wheel.name}: empty {INDEX_MEMBER}")
    assets = [name for name in files if name.startswith(ASSETS_PREFIX)]
    if not assets:
        gaps.append(f"{wheel.name}: no files under {ASSETS_PREFIX}")
    elif not any(sizes[name] > 0 for name in assets):
        gaps.append(f"{wheel.name}: no file under {ASSETS_PREFIX} has content")
    if index_html:
        parser = _LocalRefs()
        parser.feed(index_html)
        parser.close()
        for ref in dict.fromkeys(parser.refs):
            relative = _local_path(ref)
            if relative is not None and not _in_wheel(relative, files):
                gaps.append(
                    f"{wheel.name}: index.html references missing local script "
                    f"or stylesheet {ref!r}"
                )
    return gaps


def main(argv: list[str]) -> int:
    dist = pathlib.Path(argv[1] if len(argv) > 1 else "dist")
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        print(f"no wheel found in {dist}/", file=sys.stderr)
        return 2
    failures = [gap for wheel in wheels for gap in problems(wheel)]
    if failures:
        for failure in failures:
            print(failure, file=sys.stderr)
        return 1
    print(f"dashboard present in {len(wheels)} wheel(s): {', '.join(w.name for w in wheels)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
