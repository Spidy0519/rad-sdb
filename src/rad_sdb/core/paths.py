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


def ensure_rad_home(*, legacy_dir: str | Path | None = None) -> Path:
    """Ensure ``~/.rad`` exists, write schema version marker, and optionally migrate legacy ``.udb``.

    Starts 100% clean for all users by default. Legacy ``./.udb`` migration only runs
    when ``legacy_dir`` is explicitly passed or ``RAD_MIGRATE_LEGACY=1`` is set.
    Never overwrites existing files in ``~/.rad`` and never deletes the legacy directory.
    """
    home = get_rad_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "secrets").mkdir(parents=True, exist_ok=True)

    # Opt-in non-destructive copy of legacy ./.udb pointer/provider files
    effective_legacy: str | Path | None = legacy_dir
    if effective_legacy is None and os.environ.get("RAD_MIGRATE_LEGACY", "").strip() == "1":
        effective_legacy = ".udb"
    if effective_legacy is not None:
        leg = Path(effective_legacy)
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
