"""Keep every uploaded statement JSON as a file, exactly as it was uploaded.

Layout (under STATEMENTS_DIR, a folder on the Mini PC mounted into the
backend container):

    2026/
      2026-09/
        2026-09-30_dbs_dbs+robo_import-12.json
      2026-10/
        2026-10-14_citi_citi_import-15.json
    _deleted/
        2026-09-30_dbs_dbs+robo_import-12__deleted-20261201T0930.json

- Folder = the statement month: the month the statement period ENDS, the same
  rule the Import tab's year grid uses.
- File name = <period end>_<institution>_<account refs>_import-<id>.json, so it
  sorts by date and points back to the import in the app.
- Contents = the uploaded bytes, unchanged.
- Deleting an import in the app moves its file to _deleted/ rather than
  erasing it.

The database stays the source of truth for the ledger; these files are the
original documents, for re-reading or re-importing later.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger(__name__)

DELETED = "_deleted"


def base_dir() -> Path:
    return Path(os.getenv("STATEMENTS_DIR", "/data/statements"))


def _slug(text: str | None, fallback: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:40] or fallback


def filename(import_id: int, period_end: Optional[date], institution: Optional[str],
             refs: Iterable[str]) -> str:
    end = period_end.isoformat() if period_end else "undated"
    ref_part = "+".join(sorted(_slug(r, "acct") for r in refs if r))[:80] or "no-account"
    return f"{end}_{_slug(institution, 'statement')}_{ref_part}_import-{import_id}.json"


def month_dir(statement_month: Optional[date]) -> Path:
    if statement_month is None:
        return base_dir() / "undated"
    return base_dir() / f"{statement_month.year:04d}" / f"{statement_month:%Y-%m}"


def save(import_id: int, raw: bytes, *, statement_month: Optional[date],
         period_end: Optional[date], institution: Optional[str], refs: Iterable[str]) -> Path:
    """Write the original upload. Atomic: a crash never leaves half a file."""
    folder = month_dir(statement_month)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename(import_id, period_end, institution, refs)
    tmp = path.with_suffix(".json.partial")
    tmp.write_bytes(raw)
    os.replace(tmp, path)
    return path


def find(import_id: int) -> Optional[Path]:
    """The kept file for an import (not deleted ones), or None."""
    root = base_dir()
    if not root.is_dir():
        return None
    suffix = f"_import-{import_id}.json"
    for p in root.glob(f"*/*/*{suffix}"):
        if p.parent.parent.name != DELETED:
            return p
    for p in root.glob(f"undated/*{suffix}"):
        return p
    return None


def relative(path: Path) -> str:
    try:
        return str(path.relative_to(base_dir()))
    except ValueError:
        return str(path)


def retire(import_id: int) -> Optional[Path]:
    """Move an import's file to _deleted/ (kept, just out of the way)."""
    path = find(import_id)
    if path is None:
        return None
    dest_dir = base_dir() / DELETED
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M")
    dest = dest_dir / f"{path.stem}__deleted-{stamp}.json"
    os.replace(path, dest)
    return dest
