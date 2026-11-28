"""Audit 2026-11, S-03: a new recovery key renews the whole key hierarchy (docs/SECURITY.md, vault and encryption).

The old recovery key with an old backup opens that backup only, never what is written afterwards; every private
table is encrypted again, except the append-only ledger, which stays readable; a crash at any step leaves a vault
that opens. Fake keyring, temporary database, no network.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from goulot.api.context import AppContext
from goulot.db.backup import backup
from goulot.db.connection import Database
from goulot.ledger import chain
from goulot.ledger.chain import PRIVATE_FIELD
from goulot.private import coverage, records
from goulot.private.legal import LEGAL_FIELD
from goulot.private.records import KINDS, LINKS_FIELD
from goulot.private.refresh import PERSONAL_FIELD, VERDICT_FIELD
from goulot.vault import keys, rotation
from goulot.vault.crypto import DecryptionError
from goulot.vault.keys import MASTER_ACCOUNT, MASTER_NEXT_ACCOUNT, MASTER_SERVICE, Vault, VaultError
from tests.conftest import MemoryKeyring
from tests.private_fixtures import with_my_chain

FICTIVE = coverage.Coverage(stock_weeks=7.0, supplier_lead_time_days=21, price_threshold_pct=6.0)


def _versions(db: Database) -> dict[str, set[int]]:
    with db.connect() as conn:
        out = {f"{c.table}.{c.field}": {r[2] for r in conn.execute(c.select, (10 ** 6,))} for c in rotation.ENCRYPTED}
        out["private_chain"] = {r[0] for r in conn.execute("SELECT key_version FROM private_chain")}
    return out


def _latest_data_version(db: Database) -> int:
    with db.connect() as conn:
        return int(conn.execute("SELECT MAX(version) FROM vault_keys WHERE kind = 'data'").fetchone()[0])


def _restore(path: Path, tmp: Path, name: str) -> Database:
    copy = tmp / name / "goulot.sqlite"
    copy.parent.mkdir()
    shutil.copy(path, copy)
    return Database(copy)


def test_old_recovery_key_and_old_backup_open_nothing_written_after(ctx: AppContext, tmp_path: Path,
                                                                   fake_keyring: MemoryKeyring) -> None:
    material_id = with_my_chain(ctx)
    first_key = ctx.vault.new_recovery_key()  # the key printed on paper, say
    coverage.put(ctx.db, ctx.vault, material_id, FICTIVE)
    old_backup = backup(ctx.db, ctx.settings.backup_dir)  # e.g. a Time Machine copy from before the renewal
    new_key = ctx.vault.new_recovery_key()
    assert not ctx.vault.check_recovery_key(first_key) and ctx.vault.check_recovery_key(new_key)
    coverage.put(ctx.db, ctx.vault, "CAS-FICTIF", coverage.Coverage(stock_weeks=9.0))  # written after the renewal
    current = _restore(ctx.settings.db_path, tmp_path, "current")

    fake_keyring.store.clear()  # someone else's Mac: empty keychain
    Vault(_restore(old_backup, tmp_path, "old")).recover(first_key)  # old printed key + old backup → old master key
    thief = Vault(current)
    with pytest.raises((VaultError, DecryptionError)):
        coverage.list_all(current, thief)  # neither the rows re-encrypted nor the new ones
    with current.connect() as conn, pytest.raises((VaultError, DecryptionError)):
        records.read_all(conn, thief, "chain")  # nor Ma chaîne, whose revisions were written again

    # The owner, with the new key, gets everything back on a new Mac.
    fake_keyring.store.clear()
    owner = Vault(current)
    owner.recover(new_key)
    assert {c["material_ref"] for c in coverage.list_all(current, owner)} == {material_id, "CAS-FICTIF"}


def test_every_private_table_is_encrypted_again_and_still_reads(ctx: AppContext) -> None:
    material_id = with_my_chain(ctx)
    coverage.put(ctx.db, ctx.vault, material_id, FICTIVE)
    records.add(ctx.db, ctx.vault, "signal", {"material_id": material_id, "type": "delay", "date": "2026-11-02"})
    records.add(ctx.db, ctx.vault, "quote", {"material_id": material_id, "date": "2026-11-02", "unit_price": 1.0})
    records.add(ctx.db, ctx.vault, "purchase", {"material_id": material_id, "date": "2026-11-02", "quantity": 2.0})
    with ctx.db.transaction() as conn:
        records.write_links(conn, ctx.vault, material_id, {"EVT-1": {"sites": ["beta"], "how": ["nom"]}})
        seq = chain.append(conn, "verdict", {"scope": "personal"}, material_id=material_id,
                           private={"window_weeks": 3.0}, vault=ctx.vault)
    before = _versions(ctx.db)
    assert before["private_chain"] == {1} and before["user_coverage.coverage.v1"] == {1}
    count = records.verify_all(ctx.db, ctx.vault)
    with ctx.db.connect() as conn:
        ledger_version = conn.execute("SELECT private_key_version FROM ledger WHERE seq = ?", (seq,)).fetchone()[0]
    ctx.vault.new_recovery_key()
    latest = _latest_data_version(ctx.db)
    assert latest == 2
    after = _versions(ctx.db)
    assert all(v <= {latest} for v in after.values()), after  # nothing left on the old data key…
    with ctx.db.connect() as conn:
        assert conn.execute("SELECT private_key_version FROM ledger WHERE seq = ?", (seq,)).fetchone()[0] == \
            ledger_version  # …but the ledger, append-only, untouched
        assert chain.verify(conn).ok
        assert chain.private_fields(conn, ctx.vault, seq) == {"window_weeks": 3.0}
        assert records.read_links(conn, ctx.vault, material_id)["EVT-1"]["sites"] == ["beta"]
        assert len(records.read_all(conn, ctx.vault, "chain")) == 1
        for kind in ("signal", "quote", "purchase"):
            assert len(records.read_all(conn, ctx.vault, kind)) == 1
    assert coverage.list_all(ctx.db, ctx.vault)[0]["stock_weeks"] == 7.0
    assert records.verify_all(ctx.db, ctx.vault) == count


def test_verdict_digests_written_before_still_verify(ctx: AppContext) -> None:
    with_my_chain(ctx)
    inputs = {"stock_weeks": 7.0, "events": ["EVT-1"]}
    before = ctx.vault.inputs_digest(inputs)
    ctx.vault.new_recovery_key()
    after = ctx.vault.inputs_digest(inputs)
    assert after != before  # new digests use the new HMAC key…
    assert ctx.vault.inputs_digest_matches(inputs, before) and ctx.vault.inputs_digest_matches(inputs, after)
    assert not ctx.vault.inputs_digest_matches({"stock_weeks": 8.0, "events": ["EVT-1"]}, before)


def test_a_crash_before_the_commit_keeps_the_old_keys(ctx: AppContext, monkeypatch: pytest.MonkeyPatch,
                                                      fake_keyring: MemoryKeyring) -> None:
    material_id = with_my_chain(ctx)
    old_key = ctx.vault.new_recovery_key()
    coverage.put(ctx.db, ctx.vault, material_id, FICTIVE)
    master = fake_keyring.store[(MASTER_SERVICE, MASTER_ACCOUNT)]

    def crash(*_: object, **__: object) -> int:
        raise RuntimeError("power cut")

    monkeypatch.setattr(Vault, "_reencrypt", crash)
    with pytest.raises(RuntimeError):
        ctx.vault.new_recovery_key()
    monkeypatch.undo()
    assert fake_keyring.store[(MASTER_SERVICE, MASTER_ACCOUNT)] == master  # rolled back: old master in force
    assert ctx.vault.check_recovery_key(old_key)
    assert coverage.list_all(ctx.db, ctx.vault)[0]["stock_weeks"] == 7.0
    ctx.vault.new_recovery_key()  # a later renewal goes through, the waiting key overwritten
    assert (MASTER_SERVICE, MASTER_NEXT_ACCOUNT) not in fake_keyring.store


def test_a_crash_after_the_commit_promotes_the_waiting_master(ctx: AppContext, monkeypatch: pytest.MonkeyPatch,
                                                              fake_keyring: MemoryKeyring) -> None:
    material_id = with_my_chain(ctx)
    coverage.put(ctx.db, ctx.vault, material_id, FICTIVE)
    master = fake_keyring.store[(MASTER_SERVICE, MASTER_ACCOUNT)]
    real_store = Vault._store_master

    def crash(_: bytearray) -> None:
        raise RuntimeError("power cut")

    monkeypatch.setattr(Vault, "_store_master", staticmethod(crash))
    with pytest.raises(RuntimeError):
        ctx.vault.new_recovery_key()
    monkeypatch.setattr(Vault, "_store_master", staticmethod(real_store))
    assert fake_keyring.store[(MASTER_SERVICE, MASTER_ACCOUNT)] == master  # the keychain still has the old one…
    assert coverage.list_all(ctx.db, ctx.vault)[0]["stock_weeks"] == 7.0  # …yet the vault opens: promoted
    assert fake_keyring.store[(MASTER_SERVICE, MASTER_ACCOUNT)] != master
    assert (MASTER_SERVICE, MASTER_NEXT_ACCOUNT) not in fake_keyring.store


def test_every_encrypted_column_of_the_schema_is_rotated_or_kept_on_purpose(ctx: AppContext) -> None:
    """A new encrypted table must be added to goulot/vault/rotation.py, or the rotation would leave it on the old
    key without anyone noticing."""
    with ctx.db.connect() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        encrypted = set()
        for t in tables:
            cols = {r[1]: r[2] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))}
            for name, kind in cols.items():
                if kind == "BLOB" and any(c.endswith("key_version") for c in cols) and t != "vault_keys":
                    encrypted.add((t, name))
    rotated = {(c.table, c.select.split(",")[1].strip()) for c in rotation.ENCRYPTED} | {("private_chain", "payload")}
    assert encrypted == rotated | rotation.KEPT, encrypted ^ (rotated | rotation.KEPT)
    # The logical field names are the ones the code writes with.
    fields = {c.field for c in rotation.ENCRYPTED} | {rotation.CHAIN_FIELD}
    assert fields == {f for _, f in KINDS.values()} | {LINKS_FIELD, LEGAL_FIELD, VERDICT_FIELD, PERSONAL_FIELD,
                                                       coverage.FIELD, "compliance_profile.v1"}
    assert PRIVATE_FIELD == "ledger_private.v1" and keys.MASTER_NEXT_ACCOUNT != keys.MASTER_ACCOUNT
