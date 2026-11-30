from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import sys
from pathlib import Path

import keyring
from keyring.backend import KeyringBackend
from keyring.errors import KeyringError


SECRET_FIELDS = ("clientsecret", "accesstoken", "refreshtoken", "apitoken")
CHUNK_SIZE = 500
MAX_CHUNKS = 200

def platform_credential_errors(platform: str) -> tuple[type[Exception], ...]:
    if platform == "win32":
        from win32ctypes.pywin32.pywintypes import error

        return (error,)
    if platform.startswith("linux"):
        errors: list[type[Exception]] = []
        try:
            exception_module = importlib.import_module("secretstorage.exceptions")
        except ImportError:
            pass
        else:
            errors.append(exception_module.SecretStorageException)
        try:
            dbus = importlib.import_module("dbus")
        except ImportError:
            pass
        else:
            errors.append(dbus.DBusException)
        return tuple(errors)
    return ()


CREDENTIAL_BACKEND_ERRORS = (KeyringError, OSError, RuntimeError) + platform_credential_errors(sys.platform)


class CredentialStoreError(OSError):
    pass


def select_backend() -> KeyringBackend:
    allowed = {
        "win32": {"keyring.backends.Windows"},
        "darwin": {"keyring.backends.macOS"},
        "linux": {"keyring.backends.SecretService", "keyring.backends.kwallet"},
    }
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    try:
        backend = keyring.get_keyring()
        candidates = (
            backend.backends
            if type(backend).__module__ == "keyring.backends.chainer"
            else [backend]
        )
    except CREDENTIAL_BACKEND_ERRORS as error:
        raise CredentialStoreError(f"Could not initialize the OS credential store: {error}") from error
    for candidate in candidates:
        if type(candidate).__module__ in allowed.get(platform, set()):
            return candidate
    raise CredentialStoreError("No supported operating-system credential store is available.")


class CredentialStore:
    def __init__(self, config_path: Path) -> None:
        self.backend = select_backend()
        identifier = hashlib.sha256(str(config_path.resolve()).encode("utf-8")).hexdigest()
        self.prefix = f"PyJira:{identifier}"

    def _service(self, reference: str, key: str) -> str:
        return f"{self.prefix}:{reference}:{key}"

    def _get(self, reference: str, key: str) -> str | None:
        try:
            return self.backend.get_password(self._service(reference, key), "PyJira")
        except CREDENTIAL_BACKEND_ERRORS as error:
            raise CredentialStoreError(f"Could not read the OS credential store: {error}") from error

    def _set(self, reference: str, key: str, value: str) -> None:
        try:
            self.backend.set_password(self._service(reference, key), "PyJira", value)
        except CREDENTIAL_BACKEND_ERRORS as error:
            raise CredentialStoreError(f"Could not write to the OS credential store: {error}") from error

    def _delete(self, reference: str, key: str) -> None:
        try:
            self.backend.delete_password(self._service(reference, key), "PyJira")
        except CREDENTIAL_BACKEND_ERRORS as error:
            raise CredentialStoreError(f"Could not delete from the OS credential store: {error}") from error

    def check_available(self) -> None:
        self._get("availability", "probe")

    def _counts(self, reference: str) -> dict[str, int]:
        """Validate the stored chunk manifest before reading or deleting credentials."""
        if not re.fullmatch(r"[a-f0-9]{32}", reference):
            raise CredentialStoreError("The saved credential reference is invalid.")
        raw = self._get(reference, "manifest")
        if raw is None:
            raise CredentialStoreError("The saved Jira credentials are missing from the OS credential store.")

        def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate manifest field.")
                result[key] = value
            return result

        try:
            counts = json.loads(raw, object_pairs_hook=unique_fields)
        except (ValueError, TypeError) as error:
            raise CredentialStoreError("The saved credential manifest is invalid.") from error
        if not isinstance(counts, dict) or set(counts) != set(SECRET_FIELDS) or any(
            type(count) is not int or count < 0 or count > MAX_CHUNKS for count in counts.values()
        ):
            raise CredentialStoreError("The saved credential manifest is invalid.")
        return counts

    def load(self, reference: str) -> dict[str, str]:
        counts = self._counts(reference)
        result = {}
        for field in SECRET_FIELDS:
            chunks = []
            for index in range(counts[field]):
                chunk = self._get(reference, f"{field}:{index}")
                if not isinstance(chunk, str) or not chunk or len(chunk) > CHUNK_SIZE:
                    raise CredentialStoreError("The saved Jira credentials are incomplete or invalid.")
                chunks.append(chunk)
            result[field] = "".join(chunks)
        return result

    def save(self, reference: str, values: dict[str, str]) -> None:
        written = []
        counts = {}
        try:
            for field in SECRET_FIELDS:
                value = values[field]
                chunks = [value[index:index + CHUNK_SIZE] for index in range(0, len(value), CHUNK_SIZE)]
                if len(chunks) > MAX_CHUNKS:
                    raise CredentialStoreError("A Jira credential is too large for the credential store.")
                counts[field] = len(chunks)
                for index, chunk in enumerate(chunks):
                    key = f"{field}:{index}"
                    written.append(key)
                    self._set(reference, key, chunk)
            written.append("manifest")
            self._set(reference, "manifest", json.dumps(counts))
        except CredentialStoreError:
            self._delete_written(reference, written)
            raise

    def _delete_written(self, reference: str, keys: list[str]) -> None:
        for key in keys:
            try:
                if self._get(reference, key) is not None:
                    self._delete(reference, key)
            except CredentialStoreError as error:
                logging.warning("Could not remove an obsolete credential-store entry: %s", error)

    def delete(self, reference: str) -> None:
        counts = self._counts(reference)
        keys = [f"{field}:{index}" for field in SECRET_FIELDS for index in range(counts[field])]
        keys.append("manifest")
        self._delete_written(reference, keys)
