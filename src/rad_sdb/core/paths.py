"""Cross-platform user data/config directory management (``~/.rad``) with legacy ``.udb`` migration."""

from __future__ import annotations

import contextlib
import os
import shutil
from pathlib import Path

APP_DIR_NAME = ".rad"
CONFIG_VERSION = 1
_VERSION_FILE = "version.txt"


def get_rad_home() -> Path:
    """Return ``$RAD_HOME`` or ``~/.rad`` (created lazily when needed)."""
    override = os.environ.get("RAD_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / APP_DIR_NAME).resolve()


def ensure_rad_home(*, legacy_dir: str | Path | None = ".udb") -> Path:
    """Ensure ``~/.rad`` exists, write schema version marker, and safely migrate legacy ``.udb`` files.

    Never overwrites existing files in ``~/.rad`` and never deletes the legacy directory.
    """
    home = get_rad_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "secrets").mkdir(parents=True, exist_ok=True)

    # One-time non-destructive copy of legacy ./.udb pointer/provider files
    if legacy_dir is not None:
        leg = Path(legacy_dir)
        if leg.is_dir() and leg.resolve() != home:
            for fname in ("connections.json", "ai_providers.json", "metadata.db"):
                src = leg / fname
                dst = home / fname
                if src.is_file() and not dst.exists():
                    with contextlib.suppress(OSError):
                        shutil.copy2(src, dst)

    ver_file = home / _VERSION_FILE
    if not ver_file.is_file():
        ver_file.write_text(f"{CONFIG_VERSION}\n", encoding="utf-8")
    else:
        try:
            current = int(ver_file.read_text(encoding="utf-8").strip() or "0")
        except ValueError:
            current = 0
        if current < CONFIG_VERSION:
            # Future upgrade migrations run in sequence here
            ver_file.write_text(f"{CONFIG_VERSION}\n", encoding="utf-8")
    return home
