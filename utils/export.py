"""
Final-document export (Stage 0 plan §16). Pure file I/O, no model.

    outputs/{owner}/{date}_{run_id}_{role-slug}.md   the CV as the run delivered it
    outputs/{owner}/{date}_{run_id}_{role-slug}.txt  the same, Markdown stripped

`owner` stands in for `profile_id` until the profile layer exists (§B): the
backend passes the run owner's token id, the CLI passes "cli". Every path part
is slugged, so no caller-supplied text can climb out of OUTPUTS_DIR.
Writes are atomic (`jsonstore.write_text`, own temp file per call), and the two files
change together: if the second write fails, the first is put back.
"""

from __future__ import annotations

import logging
import os  # noqa: F401  (tests patch export.os.replace)
import re
from datetime import datetime, timezone
from pathlib import Path

import config
from backend.jsonstore import write_text
from state.state import Document

log = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[^a-z0-9_-]+")


def _slug(text: str | None, fallback: str, limit: int = 40) -> str:
    slug = _UNSAFE.sub("-", (text or "").lower()).strip("-")[:limit].strip("-")
    return slug or fallback


def _atomic_write(path: Path, text: str) -> None:
    write_text(path, text)


def plain_text(markdown: str) -> str:
    """The CV without Markdown markup: headings lose their #, bold loses its **,
    bullets become "•". Only the markup render_markdown emits is handled."""
    lines = []
    for line in markdown.splitlines():
        line = re.sub(r"^#{1,6}\s+", "", line)
        line = re.sub(r"^[-*]\s+", "• ", line)
        line = line.replace("**", "").rstrip()   # also drops the "  " Markdown line break
        lines.append(line)
    return "\n".join(lines).strip() + "\n"


def export_document(document: Document, *, owner: str, run_id: str,
                    role_title: str | None = None, when: datetime | None = None) -> dict[str, Path]:
    """Write the final document as .md and .txt. Returns {"md": path, "txt": path}.

    Raises if either write fails, with the previous pair (or no pair) left in place.
    """
    when = when or datetime.now(timezone.utc)
    folder = config.OUTPUTS_DIR / _slug(owner, "unknown")
    stem = f"{when:%Y-%m-%d}_{_slug(run_id, 'run')}_{_slug(role_title, _slug(document.kind, 'document'))}"
    paths = {"md": folder / f"{stem}.md", "txt": folder / f"{stem}.txt"}
    txt = paths["txt"]
    before = txt.read_bytes().decode("utf-8") if txt.exists() else None
    _atomic_write(txt, plain_text(document.content))
    try:
        _atomic_write(paths["md"], document.content)
    except BaseException:
        # A new .txt beside an old or missing .md would be two versions of one CV.
        try:
            if before is None:
                txt.unlink(missing_ok=True)
            else:
                _atomic_write(txt, before)
        except OSError as exc:
            log.error("export: %s could not be put back (%s)", txt.name, type(exc).__name__)
        raise
    return paths
