"""Key hierarchy (docs/SECURITY.md, vault and encryption).

- Master key, 256 bits, in the keychain item `goulot-vault` (separate from the `goulot` service).
- Versioned data keys and the ledger HMAC key, wrapped by the master key, in `vault_keys`.
- A copy of the master key wrapped by a key derived (HKDF-SHA-256) from the recovery key.
The master key is never written to the database or to a backup.

A new recovery key rotates the whole hierarchy (audit 2026-11, S-03): new master key, new data key, new ledger HMAC
key, every private row encrypted again (goulot/vault/rotation.py). Older data and HMAC keys stay, wrapped by the
new master key, for the append-only ledger. The new master key waits in a second keychain item until the database
is committed, so that a crash in between never leaves the keychain and the database apart.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

import keyring
import keyring.errors
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from goulot.db.connection import Database, get_setting, set_setting, utcnow
from goulot.security.audit import audit
from goulot.vault import recovery, rotation
from goulot.vault.crypto import (
    KEY_BYTES,
    DecryptionError,
    decrypt_field,
    encrypt_field,
    unwrap_key,
    wrap_key,
    zeroize,
)

MASTER_SERVICE = "goulot-vault"
MASTER_ACCOUNT = "master-key"
MASTER_NEXT_ACCOUNT = "master-key-next"  # a rotation under way (`new_recovery_key`)
_SALT_BYTES = 16


class VaultError(Exception):
    pass


class VaultNotConfigured(VaultError):
    pass


class MasterKeyUnavailable(VaultError):
    pass


def _recovery_kek(raw: bytes, salt: bytes) -> bytearray:
    hkdf = HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt, info=b"goulot:v1:recovery")
    return bytearray(hkdf.derive(raw))


def _wrap_master_for_recovery(master: bytearray, raw_recovery: bytes) -> bytes:
    salt = os.urandom(_SALT_BYTES)
    kek = _recovery_kek(raw_recovery, salt)
    try:
        return salt + wrap_key(kek, master, "master_recovery")
    finally:
        zeroize(kek)


def _unwrap_master_with_recovery(blob: bytes, raw_recovery: bytes) -> bytearray:
    kek = _recovery_kek(raw_recovery, blob[:_SALT_BYTES])
    try:
        return unwrap_key(kek, blob[_SALT_BYTES:], "master_recovery")
    finally:
        zeroize(kek)


class Vault:
    def __init__(self, db: Database) -> None:
        self.db = db

    # --- state -----------------------------------------------------------------------------------------
    def is_configured(self) -> bool:
        with self.db.connect() as conn:
            return conn.execute("SELECT 1 FROM vault_keys WHERE kind = 'master_recovery'").fetchone() is not None

    def recovery_confirmed(self) -> bool:
        with self.db.connect() as conn:
            return get_setting(conn, "vault_recovery_confirmed") == "1"

    def mark_recovery_confirmed(self) -> None:
        with self.db.transaction() as conn:
            set_setting(conn, "vault_recovery_confirmed", "1")
            audit(conn, "vault_recovery_key_confirmed")

    # --- master key ------------------------------------------------------------------------------------
    @staticmethod
    def _store_master(master: bytearray) -> None:
        keyring.set_password(MASTER_SERVICE, MASTER_ACCOUNT, base64.b64encode(bytes(master)).decode("ascii"))

    @staticmethod
    def master_available() -> bool:
        return bool(keyring.get_password(MASTER_SERVICE, MASTER_ACCOUNT))

    @staticmethod
    def _load_master() -> bytearray:
        value = keyring.get_password(MASTER_SERVICE, MASTER_ACCOUNT)
        if not value:
            raise MasterKeyUnavailable("Clé maîtresse absente du trousseau.")
        raw = bytearray(base64.b64decode(value))
        if len(raw) != KEY_BYTES:
            raise MasterKeyUnavailable("Clé maîtresse illisible.")
        return raw

    @contextmanager
    def _master(self) -> Iterator[bytearray]:
        master = self._load_master()
        try:
            yield master
        finally:
            zeroize(master)

    @staticmethod
    def _load_next() -> bytearray | None:
        value = keyring.get_password(MASTER_SERVICE, MASTER_NEXT_ACCOUNT)
        if not value:
            return None
        raw = bytearray(base64.b64decode(value))
        return raw if len(raw) == KEY_BYTES else None

    @staticmethod
    def _forget_next() -> None:
        with suppress(keyring.errors.PasswordDeleteError):
            keyring.delete_password(MASTER_SERVICE, MASTER_NEXT_ACCOUNT)

    def _unwrap_any(self, wrapped: bytes, label: str) -> bytearray:
        """Unwrap with the master key; if it fails while a rotation was committed but its new master key not yet
        moved into place (crash, or another process), the waiting key is tried and, if it opens, promoted."""
        with self._master() as master:
            try:
                return unwrap_key(master, wrapped, label)
            except DecryptionError:
                pending = self._load_next()
                if pending is None:
                    raise
        try:
            key = unwrap_key(pending, wrapped, label)
            self._store_master(pending)
            self._forget_next()
            return key
        finally:
            zeroize(pending)

    # --- creation, recovery --------------------------------------------------------------------------
    def create(self) -> str:
        """Create the vault. Returns the recovery key, to be shown once in the Terminal."""
        if self.is_configured():
            raise VaultError("Le coffre existe déjà.")
        if self.master_available():
            raise VaultError("Une clé maîtresse existe déjà dans le trousseau : utilisez « goulot vault recover ».")
        master = bytearray(os.urandom(KEY_BYTES))
        data_key = bytearray(os.urandom(KEY_BYTES))
        ledger_key = bytearray(os.urandom(KEY_BYTES))
        raw_recovery = recovery.generate()
        try:
            with self.db.transaction() as conn:
                now = utcnow()
                conn.execute(
                    "INSERT INTO vault_keys (kind, version, wrapped, created_at) VALUES ('data', 1, ?, ?)",
                    (wrap_key(master, data_key, "data:1"), now),
                )
                conn.execute(
                    "INSERT INTO vault_keys (kind, version, wrapped, created_at) VALUES ('ledger_hmac', 1, ?, ?)",
                    (wrap_key(master, ledger_key, "ledger_hmac:1"), now),
                )
                conn.execute(
                    "INSERT INTO vault_keys (kind, version, wrapped, created_at) VALUES ('master_recovery', 1, ?, ?)",
                    (_wrap_master_for_recovery(master, raw_recovery), now),
                )
                set_setting(conn, "vault_recovery_confirmed", "0")
                set_setting(conn, "vault_user_id", os.urandom(16).hex())
                audit(conn, "vault_created")
                self._store_master(master)
            return recovery.encode(raw_recovery)
        finally:
            zeroize(master)
            zeroize(data_key)
            zeroize(ledger_key)

    def _recovery_blob(self, conn: sqlite3.Connection) -> tuple[int, bytes]:
        row = conn.execute(
            "SELECT version, wrapped FROM vault_keys WHERE kind = 'master_recovery' ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise VaultNotConfigured("Coffre non configuré.")
        return row["version"], row["wrapped"]

    def check_recovery_key(self, text: str) -> bool:
        """True if the recovery key opens the stored copy of the master key."""
        raw = recovery.decode(text)
        with self.db.connect() as conn:
            _, blob = self._recovery_blob(conn)
        try:
            master = _unwrap_master_with_recovery(blob, raw)
        except DecryptionError:
            return False
        zeroize(master)
        return True

    def recover(self, text: str, *, replace_existing: bool = False) -> None:
        """`goulot vault recover`: restore the master key into the keychain from the recovery key."""
        raw = recovery.decode(text)
        with self.db.connect() as conn:
            _, blob = self._recovery_blob(conn)
        try:
            master = _unwrap_master_with_recovery(blob, raw)
        except DecryptionError as exc:
            raise VaultError("Clé de secours refusée pour cette base.") from exc
        try:
            if self.master_available() and not replace_existing:
                with self._master() as current:
                    if hmac.compare_digest(bytes(current), bytes(master)):
                        return
                raise VaultError("Une autre clé maîtresse est déjà dans le trousseau.")
            self._store_master(master)
            with self.db.transaction() as conn:
                audit(conn, "vault_recovered")
        finally:
            zeroize(master)

    def new_recovery_key(self) -> str:
        """Issue a new recovery key and invalidate the previous one. The caller proves the vault is open.

        The whole key hierarchy is renewed with it (module docstring): an old recovery key with an old backup opens
        that backup only, never what is written afterwards. Private rows are decrypted in memory to be encrypted
        again; nothing is shown, logged or written in clear."""
        raw_recovery = recovery.generate()
        old = self._load_master()
        new = bytearray(os.urandom(KEY_BYTES))
        data_key = bytearray(os.urandom(KEY_BYTES))
        ledger_key = bytearray(os.urandom(KEY_BYTES))
        try:
            # 1. The new master key waits in its own item: a crash before the commit leaves the old one in force.
            keyring.set_password(MASTER_SERVICE, MASTER_NEXT_ACCOUNT, base64.b64encode(bytes(new)).decode("ascii"))
            with self.db.transaction() as conn:
                version, _ = self._recovery_blob(conn)
                for row in conn.execute("SELECT kind, version, wrapped FROM vault_keys "
                                        "WHERE kind IN ('data', 'ledger_hmac')").fetchall():
                    label = f"{row['kind']}:{row['version']}"
                    key = unwrap_key(old, row["wrapped"], label)
                    try:
                        conn.execute("UPDATE vault_keys SET wrapped = ? WHERE kind = ? AND version = ?",
                                     (wrap_key(new, key, label), row["kind"], row["version"]))
                    finally:
                        zeroize(key)
                now = utcnow()
                data_version = self._next_version(conn, "data")
                ledger_version = self._next_version(conn, "ledger_hmac")
                conn.execute("INSERT INTO vault_keys (kind, version, wrapped, created_at) VALUES ('data', ?, ?, ?)",
                             (data_version, wrap_key(new, data_key, f"data:{data_version}"), now))
                conn.execute(
                    "INSERT INTO vault_keys (kind, version, wrapped, created_at) VALUES ('ledger_hmac', ?, ?, ?)",
                    (ledger_version, wrap_key(new, ledger_key, f"ledger_hmac:{ledger_version}"), now))
                conn.execute(
                    "INSERT INTO vault_keys (kind, version, wrapped, created_at) VALUES ('master_recovery', ?, ?, ?)",
                    (version + 1, _wrap_master_for_recovery(new, raw_recovery), now),
                )
                conn.execute("DELETE FROM vault_keys WHERE kind = 'master_recovery' AND version <= ?", (version,))
                rows = self._reencrypt(conn, new, data_key, data_version)
                set_setting(conn, "vault_recovery_confirmed", "0")
                audit(conn, "vault_recovery_key_renewed", keys_rotated=True, rows=rows)
            # 2. Committed: the new master key takes its place.
            self._store_master(new)
            self._forget_next()
        finally:
            zeroize(old)
            zeroize(new)
            zeroize(data_key)
            zeroize(ledger_key)
        # 3. A row the server encrypted with the old data key while the rotation ran is caught here.
        with self.db.transaction() as conn:
            version, key = self._unwrap(conn, "data", None)
            try:
                with self._master() as master:
                    self._reencrypt(conn, master, key, version)
            finally:
                zeroize(key)
        with self.db.connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # no page of the old ciphertexts left in the WAL
        return recovery.encode(raw_recovery)

    @staticmethod
    def _next_version(conn: sqlite3.Connection, kind: str) -> int:
        return int(conn.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM vault_keys WHERE kind = ?",
                                (kind,)).fetchone()[0])

    def _reencrypt(self, conn: sqlite3.Connection, master: bytearray, data_key: bytearray, version: int) -> int:
        """Encrypt again, with `data_key` (version `version`), every private row written with an older data key,
        except the append-only ledger. `master` opens the older data keys. Returns the number of rows."""
        old_keys: dict[int, bytearray] = {}

        def old_key(v: int) -> bytearray:
            if v not in old_keys:
                row = conn.execute("SELECT wrapped FROM vault_keys WHERE kind = 'data' AND version = ?",
                                   (v,)).fetchone()
                if row is None:
                    raise VaultNotConfigured(f"Clé de données {v} introuvable.")
                old_keys[v] = unwrap_key(master, row["wrapped"], f"data:{v}")
            return old_keys[v]

        def again(field: str, record_id: str, v: int, blob: bytes) -> bytes:
            plaintext = bytearray(decrypt_field(old_key(v), field, record_id, v, blob))
            try:
                return encrypt_field(data_key, field, record_id, version, bytes(plaintext))
            finally:
                zeroize(plaintext)

        count = 0
        try:
            for col in rotation.ENCRYPTED:
                for record_id, blob, v in conn.execute(col.select, (version,)).fetchall():
                    conn.execute(col.update, (again(col.field, record_id, v, blob), version, record_id))
                    count += 1
            if conn.execute(rotation.CHAIN_STALE, (version,)).fetchone():
                revisions = conn.execute(rotation.CHAIN_SELECT).fetchall()
                written = [(r["id"], r["payload"] if r["key_version"] == version else again(
                    rotation.CHAIN_FIELD, r["id"], r["key_version"], r["payload"]), r["created_at"])
                    for r in revisions]
                conn.execute(rotation.CHAIN_DELETE)
                for record_id, blob, created_at in written:
                    conn.execute(rotation.CHAIN_INSERT, (record_id, blob, version, created_at))
                count += len(written)
        finally:
            for k in old_keys.values():
                zeroize(k)
        return count

    # --- data keys -------------------------------------------------------------------------------------
    def _unwrap(self, conn: sqlite3.Connection, kind: str, version: int | None) -> tuple[int, bytearray]:
        if version is None:
            row = conn.execute(
                "SELECT version, wrapped FROM vault_keys WHERE kind = ? ORDER BY version DESC LIMIT 1", (kind,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT version, wrapped FROM vault_keys WHERE kind = ? AND version = ?", (kind, version)
            ).fetchone()
        if row is None:
            raise VaultNotConfigured("Coffre non configuré.")
        return row["version"], self._unwrap_any(row["wrapped"], f"{kind}:{row['version']}")

    def encrypt_json(self, field: str, record_uuid: str, obj: Any) -> tuple[bytes, int]:
        plaintext = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self.db.connect() as conn:
            version, key = self._unwrap(conn, "data", None)
        try:
            return encrypt_field(key, field, record_uuid, version, plaintext), version
        finally:
            zeroize(key)

    def decrypt_json(self, field: str, record_uuid: str, key_version: int, blob: bytes) -> Any:
        with self.db.connect() as conn:
            _, key = self._unwrap(conn, "data", key_version)
        try:
            return json.loads(decrypt_field(key, field, record_uuid, key_version, blob))
        finally:
            zeroize(key)

    def inputs_digest(self, inputs: dict[str, Any]) -> str:
        """Keyed digest (HMAC-SHA-256) of a verdict's inputs: a plain hash would let anyone try every
        plausible stock, lead time and threshold (docs/SECURITY.md, threat 29)."""
        canonical = json.dumps(inputs, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self.db.connect() as conn:
            _, key = self._unwrap(conn, "ledger_hmac", None)
        try:
            return hmac.new(bytes(key), canonical, hashlib.sha256).hexdigest()
        finally:
            zeroize(key)

    def inputs_digest_matches(self, inputs: dict[str, Any], digest: str) -> bool:
        """True if `digest` is the keyed digest of `inputs` under any ledger HMAC key: a digest written before a key
        rotation keeps the key of its day (the ledger never changes)."""
        canonical = json.dumps(inputs, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self.db.connect() as conn:
            versions = [r[0] for r in conn.execute(
                "SELECT version FROM vault_keys WHERE kind = 'ledger_hmac' ORDER BY version DESC")]
            for v in versions:
                _, key = self._unwrap(conn, "ledger_hmac", v)
                try:
                    if hmac.compare_digest(hmac.new(bytes(key), canonical, hashlib.sha256).hexdigest(), digest):
                        return True
                finally:
                    zeroize(key)
        return False
