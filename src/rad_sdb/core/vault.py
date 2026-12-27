"""Encrypted-at-rest secret storage preferring the OS keyring with Fernet file fallback."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any

_SERVICE_NAME = "rad-sdb"


def _restrict_file_permissions(path: Path) -> None:
    """Restrict secret/key file permissions to owner read/write where supported."""
    try:
        if os.name != "nt":
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


class SecretVault:
    """Stores DB passwords and AI API keys encrypted at rest.

    Backend priority:
      1. OS keyring (Windows Credential Manager / macOS Keychain / Linux Secret Service)
         when the optional ``keyring`` package is installed and accessible.
      2. Fernet-encrypted JSON file (``~/.rad/secrets.enc``) protected by a per-install
         key file (``~/.rad/.vault_key`` with ``0600`` permissions on POSIX).
    """

    def __init__(
        self,
        data_dir: str | Path,
        *,
        prefer_keyring: bool = True,
        service_name: str = _SERVICE_NAME,
    ) -> None:
        self._dir = Path(data_dir).expanduser()
        self._enc_path = self._dir / "secrets.enc"
        self._key_path = self._dir / ".vault_key"
        self._service = service_name
        self._lock = threading.Lock()
        self._keyring = self._probe_keyring() if prefer_keyring else None

    @staticmethod
    def _probe_keyring() -> Any | None:
        try:
            import keyring
            from keyring.backends.fail import Keyring as FailKeyring

            backend = keyring.get_keyring()
            if isinstance(backend, FailKeyring):
                return None
            return keyring
        except Exception:
            return None

    @property
    def backend_name(self) -> str:
        return "os_keyring" if self._keyring is not None else "fernet_file"

    def _get_fernet(self) -> Any:
        from cryptography.fernet import Fernet

        self._dir.mkdir(parents=True, exist_ok=True)
        if not self._key_path.is_file():
            raw_key = Fernet.generate_key()
            self._key_path.write_bytes(raw_key)
            _restrict_file_permissions(self._key_path)
        else:
            raw_key = self._key_path.read_bytes().strip()
        return Fernet(raw_key)

    def _read_store(self) -> dict[str, str]:
        if not self._enc_path.is_file():
            return {}
        try:
            fernet = self._get_fernet()
            decrypted = fernet.decrypt(self._enc_path.read_bytes())
            data = json.loads(decrypted.decode("utf-8"))
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_store(self, data: dict[str, str]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        fernet = self._get_fernet()
        payload = json.dumps(data, sort_keys=True).encode("utf-8")
        token = fernet.encrypt(payload)
        tmp = self._enc_path.with_suffix(".enc.tmp")
        tmp.write_bytes(token)
        _restrict_file_permissions(tmp)
        os.replace(tmp, self._enc_path)
        _restrict_file_permissions(self._enc_path)

    def set_secret(self, name: str, value: str) -> None:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Secret name must not be empty.")
        if self._keyring is not None:
            try:
                self._keyring.set_password(self._service, clean_name, value)
                return
            except Exception:
                pass
        with self._lock:
            store = self._read_store()
            store[clean_name] = value
            self._write_store(store)

    def get_secret(self, name: str) -> str | None:
        clean_name = name.strip()
        if not clean_name:
            return None
        if self._keyring is not None:
            try:
                val = self._keyring.get_password(self._service, clean_name)
                if val is not None:
                    return str(val)
            except Exception:
                pass
        with self._lock:
            return self._read_store().get(clean_name)

    def delete_secret(self, name: str) -> None:
        clean_name = name.strip()
        if not clean_name:
            return
        if self._keyring is not None:
            with contextlib.suppress(Exception):
                self._keyring.delete_password(self._service, clean_name)
        with self._lock:
            store = self._read_store()
            if clean_name in store:
                store.pop(clean_name, None)
                self._write_store(store)

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.backend_name,
            "encrypted_at_rest": True,
            "vault_file": str(self._enc_path) if self._keyring is None else None,
        }
