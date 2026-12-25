"""EPUB file/body state predicates — the single owner of file-level facts.

This module exposes two pure checks:

* :func:`inspect_epub` — open a candidate EPUB once and return
  ``(is_readable, is_complete)``, where ``is_complete`` requires at least one
  real file entry under ``images/`` and no unresolved image markers in XHTML;
* :func:`needs_epub` — decide whether a novel body warrants an EPUB
  (``True`` / ``False``), or ``None`` when the body is unavailable.

Marker syntax is delegated to :mod:`copixiv.core.text`:
:func:`copixiv.core.text.has_image_placeholders` for text and
:func:`copixiv.core.text.has_image_placeholders_bytes` for raw XHTML bytes.

Persisted ``(has_epub, file_missing)`` state transitions belong to the
maintenance/reconciler layer rather than this module.
"""

from __future__ import annotations

import zipfile
import zlib
from pathlib import Path

from copixiv.core.text import (
    has_image_placeholders,
    has_image_placeholders_bytes,
)

# Members scanned for raw markers / read as text.  Kept case-insensitive
# because real EPUBs ship ``.XHTML`` and ``.HTML``.
_TEXT_SUFFIXES = (".xhtml", ".html", ".htm")

# The illustration folder inside the generated EPUB.  Deliberately only
# ``images/``: the cover lives at ``cover.jpg`` and must not satisfy this
# check, or every cover-only EPUB would pass as having its illustrations
# embedded (the 216-filelineage regression).
_IMAGES_PREFIX = "images/"


def inspect_epub(path: Path) -> tuple[bool, bool]:
    """Return ``(is_readable, is_complete)`` in a single ZIP open.

    * ``is_readable``: *path* exists and opens as a valid ZIP container.
    * ``is_complete``: *is_readable*, embeds at least one illustration under
      ``images/``, and carries no unresolved raw image markers in XHTML.
    """
    if not path.is_file():
        return False, False
    try:
        with zipfile.ZipFile(path) as archive:
            if not _archive_has_images(archive):
                return True, False
            try:
                has_markers = _archive_has_raw_markers(archive)
            except (OSError, KeyError, zipfile.BadZipFile, zlib.error, RuntimeError):
                return True, False
            return True, not has_markers
    except (OSError, zipfile.BadZipFile):
        return False, False


# ---------------------------------------------------------------------------
# Archive-level helpers
# ---------------------------------------------------------------------------


def _archive_has_raw_markers(archive: zipfile.ZipFile) -> bool:
    """Scan *archive*'s XHTML members for an unresolved marker.

    Read/decompression errors (CRC mismatch, truncated stream, missing member)
    propagate so callers like :func:`inspect_epub` treat a damaged archive as
    incomplete rather than clean.
    """
    for name in archive.namelist():
        if not name.lower().endswith(_TEXT_SUFFIXES):
            continue
        if has_image_placeholders_bytes(archive.read(name)):
            return True
    return False


def _archive_has_images(archive: zipfile.ZipFile) -> bool:
    """True when *archive* carries a real file entry under ``images/``."""
    # A real file entry, not the "images/" directory entry itself — an empty
    # EPUB can carry the directory and nothing in it.
    return any(_IMAGES_PREFIX in info.filename and not info.is_dir() for info in archive.infolist())


def needs_epub(body: str | None) -> bool | None:
    """Whether *body* warrants an EPUB, or ``None`` when it cannot be judged.

    ``True`` = the text has image placeholders (something to embed),
    ``False`` = plain text (building would create an empty shell), ``None`` =
    the caller has no body at all (a metadata-only draft) and must not guess.
    This is a thin, named wrapper over the marker predicate so call sites stop
    spelling out ``has_image_placeholders(...)`` with their own coalescing.
    """
    if body is None:
        return None
    return has_image_placeholders(body)


__all__ = [
    "inspect_epub",
    "needs_epub",
]
