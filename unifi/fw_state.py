"""Remember the firmware version adopted from a Protect push across restarts.

process_upgrade() adopts a pushed version in memory only. A restart fell back
to --fw-version, so Protect offered (and pushed) the same update again every
day. With --fw-state-file the adopted version is written to disk and picked
up at the next start when it is newer than --fw-version.
"""

import os
import re
import tempfile
from pathlib import Path
from typing import Optional

_DOTTED = re.compile(r"\d+(?:\.\d+)+")


def _key(version: str) -> Optional[tuple]:
    """Comparable form of "5.6.29" or "UVC.S2L.v4.23.8.67.0eba6e3...."."""
    match = _DOTTED.search(version)
    return tuple(int(part) for part in match.group().split(".")) if match else None


def newest(configured: str, path: Optional[Path], logger) -> str:
    """The saved version when it is newer than `configured`, else `configured`.

    --fw-version wins once it catches up, so bumping the flag is never
    overruled by an old state file. Anything unreadable is ignored.
    """
    if path is None:
        return configured
    try:
        saved = Path(path).read_text().strip()
    except FileNotFoundError:
        return configured
    except (OSError, UnicodeDecodeError) as e:
        logger.warning(f"Ignoring firmware state file {path}: {e}")
        return configured
    saved_key, configured_key = _key(saved), _key(configured)
    if (
        not saved
        or len(saved) > 100
        or not saved.isprintable()
        or saved_key is None
        or configured_key is None
        or saved_key <= configured_key
    ):
        return configured
    logger.info(f"Using firmware {saved} adopted earlier (--fw-version {configured})")
    return saved


def save(path: Optional[Path], version: str, logger) -> None:
    """Write `version` atomically. Failure only costs the next restart."""
    if path is None:
        return
    path = Path(path)
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(version + "\n")
                handle.flush()
                os.fsync(handle.fileno())
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"Could not save firmware version to {path}: {e}")
