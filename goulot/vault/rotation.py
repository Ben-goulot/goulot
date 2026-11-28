"""Every encrypted column of the database, for the key rotation of a new recovery key (audit 2026-11, S-03).

A new recovery key comes with a new master key and new data and ledger HMAC keys; every private row is then
encrypted again with the new data key. Someone holding the old recovery key and an old backup recovers the old
master key, hence the old data key: they read what that backup held, and nothing written since.

The ledger is append-only (triggers, CLAUDE.md rule 12): its private fields keep the data key they were written with,
which stays wrapped by the new master key so that the ledger remains readable. Statements are written out per
column: no table or column name is ever assembled into SQL.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Column:
    table: str
    field: str  # logical field name bound into the ciphertext
    select: str  # id, blob, key version of the rows encrypted with an older key
    update: str  # (blob, version, id)


ENCRYPTED: tuple[Column, ...] = (
    Column("user_signals", "user_signal.v1",
           "SELECT id, payload, key_version FROM user_signals WHERE key_version < ?",
           "UPDATE user_signals SET payload = ?, key_version = ? WHERE id = ?"),
    Column("user_quotes", "user_quote.v1",
           "SELECT id, payload, key_version FROM user_quotes WHERE key_version < ?",
           "UPDATE user_quotes SET payload = ?, key_version = ? WHERE id = ?"),
    Column("user_purchases", "user_purchase.v1",
           "SELECT id, payload, key_version FROM user_purchases WHERE key_version < ?",
           "UPDATE user_purchases SET payload = ?, key_version = ? WHERE id = ?"),
    Column("private_links", "private_links.v1",
           "SELECT id, payload, key_version FROM private_links WHERE key_version < ?",
           "UPDATE private_links SET payload = ?, key_version = ? WHERE id = ?"),
    Column("private_legal", "private_legal.v1",
           "SELECT id, payload, key_version FROM private_legal WHERE key_version < ?",
           "UPDATE private_legal SET payload = ?, key_version = ? WHERE id = ?"),
    Column("user_coverage", "coverage.v1",
           "SELECT id, payload, key_version FROM user_coverage WHERE key_version < ?",
           "UPDATE user_coverage SET payload = ?, key_version = ? WHERE id = ?"),
    Column("mitigations", "compliance_profile.v1",
           "SELECT id, payload, key_version FROM mitigations WHERE key_version < ?",
           "UPDATE mitigations SET payload = ?, key_version = ? WHERE id = ?"),
    Column("verdicts", "verdict_inputs.v1",
           "SELECT id, inputs, inputs_key_version FROM verdicts WHERE inputs IS NOT NULL AND inputs_key_version < ?",
           "UPDATE verdicts SET inputs = ?, inputs_key_version = ? WHERE id = ?"),
    Column("verdicts", "personal_verdict.v1",
           "SELECT id, private, private_key_version FROM verdicts WHERE private IS NOT NULL "
           "AND private_key_version < ?",
           "UPDATE verdicts SET private = ?, private_key_version = ? WHERE id = ?"),
)

# Ma chaîne revisions refuse any UPDATE (trigger `private_chain_no_update`): they are written again, same id, same
# date, in their original order, with the new key. Their content does not change.
CHAIN_FIELD = "my_chain.v1"
CHAIN_SELECT = "SELECT id, payload, key_version, created_at FROM private_chain ORDER BY rowid"
CHAIN_DELETE = "DELETE FROM private_chain"
CHAIN_INSERT = "INSERT INTO private_chain (id, payload, key_version, created_at) VALUES (?, ?, ?, ?)"
CHAIN_STALE = "SELECT 1 FROM private_chain WHERE key_version < ? LIMIT 1"

# Encrypted columns left as written: the append-only ledger.
KEPT = frozenset({("ledger", "private_blob")})
