"""
Attachment staging area inside the vault.

Every downloaded attachment (email/Telegram ingestion, `gmail get-attachment`)
lands in the gitignored `<vault>/.ingest/` folder instead of a committed path.
Nothing staged is ever committed: the agent keeps a file only by moving it
into `assets/<area>/` and linking it from a note. Each new staging call first
sweeps files older than STAGING_MAX_AGE_SECONDS, so the folder stays small
without a separate cleanup job.
"""

import logging
import os
import re
import time
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

STAGING_DIRNAME = ".ingest"
STAGING_MAX_AGE_SECONDS = 24 * 60 * 60


def sanitize_filename(name: str) -> str:
    return re.sub(r"[^\w.\-]", "_", name)


def sweep_staging(staging_dir: Path, max_age_seconds: int = STAGING_MAX_AGE_SECONDS) -> int:
    """Delete staged files older than max_age_seconds. Returns how many were removed."""
    if not staging_dir.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for path in staging_dir.iterdir():
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as e:
            logger.warning("Could not sweep staged file %s: %s", path, e)
    if removed:
        logger.info("Swept %d staged attachment(s) older than %ds", removed, max_age_seconds)
    return removed


def staging_dir(vault_path) -> Path:
    """Return the vault's staging folder, creating it and sweeping old files."""
    d = Path(vault_path) / STAGING_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    sweep_staging(d)
    return d


def stage_path(vault_path, filename: str) -> Path:
    """Return a free `<vault>/.ingest/YYYY-MM-DD_<name>` path for a new attachment."""
    d = staging_dir(vault_path)
    safe = sanitize_filename(filename)
    stem, ext = os.path.splitext(safe)
    today = date.today().isoformat()
    out = d / f"{today}_{stem}{ext}"
    counter = 1
    while out.exists():
        out = d / f"{today}_{stem}_{counter}{ext}"
        counter += 1
    return out
