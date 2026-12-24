"""`goulot atlas next`: collect the answers, import them, check the new reports, quote and send, write the briefs.
Each step is committed on its own, so that an interruption loses nothing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import anthropic
import httpx2

from goulot.atlas import research, research_import, store, structuring
from goulot.atlas.products import AtlasProduct, load_products
from goulot.atlas.registries import ImportReport
from goulot.atlas.text import count, one_line
from goulot.atlas.zones import ZONES
from goulot.cli.atlas import _check, _product_names, _require_folder
from goulot.db.connection import Database, utcnow
from goulot.llm import batch
from goulot.llm.batch import BatchBackend, BatchGone, BatchResult, MapBatchBackend
from goulot.llm.budget import Budget, BudgetExceeded, CircuitOpen
from goulot.llm.client import AtlasKeyMissing, build_atlas_client
from goulot.llm.validate import SchemaError, parse_json_output, validate_schema
from goulot.net.allowlist import load_allowlist
from goulot.security.clock import SystemClock
from goulot.settings import Settings

# --- atlas next -------------------------------------------------------------------------------------------
# `<product key>-<zone>-<day>.md`: neither a key nor a zone holds a hyphen.
REPORT_NAME = re.compile(rf"(?P<key>[a-z0-9_]+)-(?P<zone>{'|'.join(ZONES)})-(?P<day>\d{{4}}-\d{{2}}-\d{{2}})\.md")


# The API's clock and the Mac's may differ a little.
CLOCK_MARGIN = timedelta(minutes=5)
API_ERRORS = (anthropic.AnthropicError, httpx2.HTTPError)


class MapBackend(BatchBackend, Protocol):
    def recent(self, since: datetime) -> list[str]: ...


@dataclass(frozen=True)
class _Ready:
    """A report that passes the checks, with its request and the known sites it holds."""

    file: str
    key: str
    zone: str
    sha256: str
    params: dict[str, Any]
    sent: dict[str, Any]


def _batch_backend(settings: Settings) -> MapBackend:
    """The Batch API on the map's own key; `AtlasKeyMissing` without it."""
    return MapBatchBackend(build_atlas_client(load_allowlist(settings.config_dir)))


def _shown(name: str) -> str:
    """A file name comes from outside: printed on one line, cut."""
    return one_line(name, 80)


def _read(path: Path, quiet: bool = False) -> bytes | None:
    """The content of a plain file of the folder. A link is never followed; anything else is said and skipped."""
    if path.is_symlink():
        problem = "c'est un lien"
    elif not path.is_file():
        problem = "ce n'est pas un fichier"
    else:
        try:
            return path.read_bytes()
        except OSError:
            problem = "fichier illisible"
    if not quiet:
        print(f"  {_shown(path.name)} : {problem}, ignoré.")
    return None


def _write(path: Path, text: str) -> None:
    """Whole or not at all; a link at that place is replaced, never written through."""
    partial = path.with_name(path.name + ".part")
    partial.unlink(missing_ok=True)
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)


def _set_report(db: Database, file: str, sha256: str, key: str, zone: str, state: str, message: str = "",
                sent: dict[str, Any] | None = None) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO atlas_reports (sha256, file, product_key, zone, state, message, sent_json, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (sha256) DO UPDATE SET file = excluded.file, "
            "product_key = excluded.product_key, zone = excluded.zone, state = excluded.state, llm_batch_id = NULL, "
            "message = excluded.message, sent_json = excluded.sent_json, recorded_at = excluded.recorded_at",
            (sha256, file, key, zone, state, message, json.dumps(sent or {}, ensure_ascii=False), utcnow()))


def _mark(db: Database, sha256: str, state: str, message: str = "") -> None:
    """A new state; the day the report was sent stays."""
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_reports SET state = ?, message = ? WHERE sha256 = ?", (state, message, sha256))


def _report_rows(db: Database) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM atlas_reports ORDER BY file")]


def _structure_path(atlas_dir: Path, report: str) -> Path:
    return atlas_dir / "structures" / f"{Path(report).stem}.json"


def _structured_shas(atlas_dir: Path) -> set[str]:
    """The reports whose answer is already paid and written: never sent again."""
    found = set()
    for path in (atlas_dir / "structures").glob("*.json"):
        raw = _read(path, quiet=True)
        try:
            found.add(str(json.loads(raw or b"")["report_sha256"]))
        except (ValueError, KeyError, TypeError, RecursionError):
            continue  # said by the import
    return found


def _answer_problem(result: BatchResult) -> str | None:
    if not result.ok or result.message is None:
        return f"l'API n'a pas traité la demande ({result.error or 'sans motif'})"
    stop = result.message.get("stop_reason")
    if stop == "max_tokens":
        return "la réponse de l'IA a été coupée (limite de longueur)"
    if stop == "refusal":
        return "l'IA a refusé de traiter ce rapport"
    return None if stop == "end_turn" else "réponse inattendue de l'IA"


def _store_answer(db: Database, atlas_dir: Path, row: dict[str, Any], result: BatchResult,
                  collected_at: str) -> None:
    """The answer is written to `structures/` before anything is imported."""
    problem = _answer_problem(result)
    output: dict[str, Any] = {}
    if problem is None:
        message = result.message or {}
        try:
            output = validate_schema(structuring.SCHEMA, parse_json_output(list(message.get("content") or [])))
        except SchemaError:
            problem = "la réponse de l'IA n'a pas le format attendu"
    if problem:
        _mark(db, row["sha256"], "refused", problem)
        print(f"  {_shown(row['file'])} : {problem}. Le rapport reste à envoyer.")
        return
    cited = {str(number) for number in research_import.cited_known_ids(output)}
    record = {"report": row["file"], "report_sha256": row["sha256"], "model": message.get("model"),
              "message_id": message.get("id"), "collected_at": collected_at, "output": output,
              "known": {n: identity for n, identity in json.loads(row["sent_json"]).items() if n in cited}}
    path = _structure_path(atlas_dir, row["file"])
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _write(path, json.dumps(record, ensure_ascii=False, indent=1) + "\n")
    except OSError:  # the answer is billed and can be read again for 29 days
        print(f"  structures/{_shown(path.name)} : écriture impossible. Retirez ce qui porte ce nom, puis relancez.")
        return
    _mark(db, row["sha256"], "structured")


def _batch_states(db: Database) -> dict[str, tuple[str, str]]:
    with db.connect() as conn:
        rows = conn.execute("SELECT id, status, collected_at FROM llm_batches WHERE purpose = ?",
                            (structuring.PURPOSE,)).fetchall()
    return {r["id"]: (r["status"], r["collected_at"] or "") for r in rows}


def _lost(db: Database) -> list[dict[str, Any]]:
    """The reports of a sending cut before its batch was known."""
    return [r for r in _report_rows(db) if r["state"] == "submitted" and r["llm_batch_id"] is None]


def _find_lost_sendings(db: Database, backend: MapBackend) -> set[str] | None:
    """A sending cut before its batch was known is looked for among the workspace's batches. Returns the batches that
    may hold its reports, to be collected like any other; None when the API did not answer."""
    lost = _lost(db)
    if not lost:
        return set()
    since = min(datetime.fromisoformat(r["recorded_at"]) for r in lost)
    try:
        recent = backend.recent(since - CLOCK_MARGIN)
    except API_ERRORS as exc:
        print(f"L'API n'a pas répondu ({type(exc).__name__}) : l'envoi interrompu sera recherché la prochaine fois.")
        return None
    states = _batch_states(db)
    attached = {r["llm_batch_id"] for r in _report_rows(db)}
    found = set()
    for batch_id in set(recent) - attached:
        status, collected = states.get(batch_id, ("", ""))
        if not status:
            with db.transaction() as conn:
                conn.execute("INSERT INTO llm_batches (id, purpose, status, request_count, submitted_at) VALUES "
                             "(?, ?, 'submitted', ?, ?)", (batch_id, structuring.PURPOSE, len(lost), utcnow()))
        # billed, then cut before the answers were written: read again
        if status in ("", "submitted") or (status == "collected"
                                           and collected >= min(r["recorded_at"] for r in lost)):
            found.add(batch_id)
    return found


def _set_aside(db: Database, batch_id: str) -> None:
    """A batch read that holds none of the lost reports (its cost is counted): never looked at again."""
    if any(r["llm_batch_id"] == batch_id for r in _report_rows(db)):
        return
    with db.transaction() as conn:
        conn.execute("UPDATE llm_batches SET status = 'ended' WHERE id = ?", (batch_id,))


def _settle_lost(db: Database, candidates: set[str]) -> None:
    """Once the answers are read: a lost report that no unknown batch can still hold never arrived, and is asked
    again."""
    attached = {r["llm_batch_id"] for r in _report_rows(db)}
    states = _batch_states(db)
    unread = {b for b, (status, _) in states.items() if status == "submitted"}
    unread |= {b for b in candidates if states.get(b, ("", ""))[0] == "collected"}
    if unread - attached:
        return
    for row in _lost(db):
        _mark(db, row["sha256"], "refused", "envoi interrompu, jamais arrivé chez Anthropic")
        print(f"  {_shown(row['file'])} : envoi interrompu, jamais arrivé chez Anthropic. Il sera redemandé.")


def _give_up(db: Database, batch_id: str) -> None:
    """A batch whose answers are gone (the API keeps them 29 days): its reports are ready to send again."""
    with db.transaction() as conn:
        conn.execute("UPDATE llm_batches SET status = 'failed' WHERE id = ?", (batch_id,))
    for row in _report_rows(db):
        if row["state"] == "submitted" and row["llm_batch_id"] == batch_id:
            _mark(db, row["sha256"], "refused", "réponse plus disponible chez Anthropic")
            print(f"  {_shown(row['file'])} : réponse plus disponible chez Anthropic. Le rapport reste à envoyer.")


def _collect(db: Database, budget: Budget, backend: MapBackend, atlas_dir: Path) -> None:
    """Answers of the ended batches, each on its own: one in error stops nothing. A batch already billed but not
    written is read again, never billed again."""
    candidates = _find_lost_sendings(db, backend)
    batches = set(candidates or ())
    states = _batch_states(db)
    batches |= {r["llm_batch_id"] for r in _report_rows(db) if r["state"] == "submitted" and r["llm_batch_id"]}
    batches |= {batch_id for batch_id, (status, _) in states.items() if status == "submitted"}
    for batch_id in sorted(batches):
        try:
            if states.get(batch_id, ("", ""))[0] == "collected":
                results = backend.results(batch_id) if backend.ended(batch_id) else None
            else:
                results = batch.collect(db, budget, backend, batch_id, structuring.PURPOSE, structuring.BUDGET)
        except (BatchGone, anthropic.NotFoundError):
            _give_up(db, batch_id)
            continue
        except API_ERRORS as exc:
            print(f"L'API n'a pas répondu pour un envoi ({type(exc).__name__}) : relancez plus tard.")
            continue
        if results is None:
            print("Mise en forme encore en cours : relancez la commande un peu plus tard.")
            continue
        sent = {structuring.custom_id(r["sha256"]): r for r in _report_rows(db)
                if r["state"] == "submitted" and r["llm_batch_id"] in (batch_id, None)}
        answered = [(sent.pop(r.custom_id), r) for r in results if r.custom_id in sent]
        with db.transaction() as conn:  # a sending found again: its reports are its own from now on
            conn.executemany("UPDATE atlas_reports SET llm_batch_id = ? WHERE sha256 = ?",
                             [(batch_id, row["sha256"]) for row, _ in answered])
        # One time per batch, kept in its files: the order of the answers, at every rebuild.
        collected_at = datetime.now(UTC).isoformat(timespec="microseconds")
        for row, result in answered:
            _store_answer(db, atlas_dir, row, result, collected_at)
        for row in sent.values():
            if row["llm_batch_id"] == batch_id:
                _mark(db, row["sha256"], "refused", "aucune réponse")
                print(f"  {_shown(row['file'])} : aucune réponse de l'API. Le rapport reste à envoyer.")
        if not answered:
            _set_aside(db, batch_id)
    if candidates is not None:
        _settle_lost(db, candidates)


def _summary(name: str, report: ImportReport) -> None:
    print(f"{_shown(name)} importé : {count(report.created, 'site créé')}, {count(report.completed, 'complété')}, "
          f"{count(report.unchanged, 'inchangé')}, {count(report.capacities, 'capacité')}, "
          f"{report.rejected} refus.")
    for error in report.errors:
        print(f"  {error}")


def _unreadable(path: Path) -> None:
    print(f"  structures/{_shown(path.name)} : fichier illisible ou hors format, rien n'est importé. Supprimez-le "
          "pour renvoyer le rapport.")


def _read_structure(path: Path) -> dict[str, Any] | None:
    """A structure file, which anyone may have edited."""
    raw = _read(path)
    if raw is None:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
        if not isinstance(record.get("known", {}), dict):
            raise ValueError("known")
        return {"report": str(record["report"]), "sha256": str(record["report_sha256"]),
                "output": validate_schema(structuring.SCHEMA, record["output"]), "known": record.get("known", {}),
                "collected_at": str(record.get("collected_at") or "")}
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):  # SchemaError included
        _unreadable(path)
        return None


def _import_one(db: Database, atlas_dir: Path, path: Path, record: dict[str, Any], names: dict[str, dict[str, str]],
                today: date, now: datetime) -> None:
    name, sha256 = record["report"], record["sha256"]
    if any(r["sha256"] == sha256 and r["state"] == "imported" for r in _report_rows(db)):
        return
    parts = REPORT_NAME.fullmatch(name)
    if not parts or parts["key"] not in names:
        print(f"  {_shown(path.name)} : produit absent de la carte ; lancez « ./bin/goulot atlas sync-products ».")
        return
    report = atlas_dir / "rapports" / name
    raw = None if report.is_symlink() else _read(report, quiet=True)
    if raw is None or hashlib.sha256(raw).hexdigest() != sha256:
        print(f"  {_shown(path.name)} : le rapport {_shown(name)} manque ou a changé depuis sa mise en forme, rien "
              "n'est importé.")
        return
    try:
        _, sources = research.read_session_report(raw.decode("utf-8"), today)
    except (research.ReportError, UnicodeDecodeError) as exc:
        print(f"  {_shown(name)} : {exc}. Rien n'est importé.")
        return
    with db.transaction() as conn:  # the values and the state of the report together: never imported twice
        resolved, missing = research_import.resolve_known_ids(conn, record["output"], record["known"])
        if missing:
            sites = ", ".join(f"« {site} »{f' ({town})' if town else ''}" for site, town in missing)
            print(f"  {_shown(name)} : des sites cités par le rapport ne sont pas sur la carte : {sites}. Placez "
                  "d'abord les registres (« ./bin/goulot atlas registries --country <pays> »), puis relancez "
                  "« ./bin/goulot atlas next ». Rien n'est importé.")
            return
        done = research_import.import_structured(conn, resolved, sources, parts["key"], parts["zone"], sha256, now)
        conn.execute(
            "INSERT INTO atlas_reports (sha256, file, product_key, zone, state, recorded_at) VALUES "
            "(?, ?, ?, ?, 'imported', ?) ON CONFLICT (sha256) DO UPDATE SET state = 'imported', message = ''",
            (sha256, name, parts["key"], parts["zone"], utcnow()))
    _summary(name, done)


def _import_structures(db: Database, atlas_dir: Path, names: dict[str, dict[str, str]], today: date,
                       now: datetime) -> None:
    """In the order the answers came, so that a rebuilt map is built as it first was: a report may cite a site that
    an earlier answer created."""
    found = [(path, record) for path in sorted((atlas_dir / "structures").glob("*.json"))
             if (record := _read_structure(path))]
    for path, record in sorted(found, key=lambda f: (f[1]["collected_at"], f[1]["report"])):
        try:
            _import_one(db, atlas_dir, path, record, names, today, now)
        except sqlite3.Error as exc:  # the base, not the file: a paid answer is never to be deleted
            print(f"  La carte n'a pas pu enregistrer « {_shown(record['report'])} » ({one_line(exc, 200)}). Rien "
                  "n'est perdu : relancez `./bin/goulot atlas next`.")
            return
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            _unreadable(path)  # the transaction is undone: nothing of it entered


def _params(db: Database, product: AtlasProduct, zone: str, text: str, sources: list[research.ReportSource],
            keys: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The request, and what tells apart each known site it holds."""
    with db.connect() as conn:
        known = research.mentioned_sites(text, research.known_sites(conn, zone))
        sent = research_import.identities(conn, {s.id for s in known})
    refs = structuring.reference_lines(sources)
    return structuring.structure_params(product, zone, text, refs, known, keys), sent


def _check_reports(db: Database, atlas_dir: Path, products: dict[str, AtlasProduct], today: date) -> list[_Ready]:
    """Reads the reports not paid for yet and says which to correct, and where."""
    paid = _structured_shas(atlas_dir)
    rows = _report_rows(db)
    states = {r["sha256"]: r for r in rows}
    in_flight = {r["file"] for r in rows if r["state"] == "submitted"}
    ready: dict[str, _Ready] = {}
    seen: dict[str, str] = {}
    for path in sorted((atlas_dir / "rapports").glob("*.md")):
        parts = REPORT_NAME.fullmatch(path.name)
        if not parts or parts["key"] not in products:
            print(f"  {_shown(path.name)} : nom ou produit inconnu (attendu : produit-zone-AAAA-MM-JJ.md).")
            continue
        raw = _read(path)
        if raw is None:
            continue
        sha256 = hashlib.sha256(raw).hexdigest()
        if sha256 in seen:
            print(f"  {_shown(path.name)} : même contenu que {_shown(seen[sha256])}, ignoré.")
            continue
        seen[sha256] = path.name
        state = states.get(sha256, {}).get("state")
        if sha256 in paid or state in ("imported", "submitted") or path.name in in_flight:
            continue
        try:
            text, sources = research.read_session_report(raw.decode("utf-8"), today)
            params, sent = _params(db, products[parts["key"]], parts["zone"], text, sources, sorted(products))
            if structuring.worst_case_usd(params) > structuring.USD_MAX_PER_REPORT:
                raise research.ReportError(1, "rapport et liste des sites connus trop longs pour le plafond d'un envoi")
        except (research.ReportError, UnicodeDecodeError) as exc:
            said = str(exc) if isinstance(exc, research.ReportError) else "fichier qui n'est pas en UTF-8"
            print(f"  À corriger : {_shown(path.name)}, {said}.")
            _set_report(db, path.name, sha256, parts["key"], parts["zone"], "refused", said)
            continue
        if state == "refused" and states[sha256]["message"]:  # why a report that reads well is asked again
            print(f"  {_shown(path.name)}, dernier essai : {states[sha256]['message']}.")
        ready[sha256] = _Ready(path.name, parts["key"], parts["zone"], sha256, params, sent)
    return list(ready.values())


def _money(usd: float) -> str:
    return f"{usd:.2f}".replace(".", ",") + " $"


def _send(db: Database, budget: Budget, backend: MapBackend, ready: list[_Ready]) -> None:
    """One Batch for those the month's budget holds, after the quote and the user's « o ». What is already on its way
    counts at its ceiling: it is not billed yet."""
    spent, cap = budget.spent(structuring.BUDGET), budget.cap(structuring.BUDGET)
    in_flight = sum(r["state"] == "submitted" for r in _report_rows(db))
    engaged = in_flight * structuring.USD_MAX_PER_REPORT
    room, worst = cap - spent - engaged, 0.0
    fits, waits = [], []
    for r in ready:
        usd = structuring.worst_case_usd(r.params)
        if worst + usd <= room + 1e-9:
            fits.append(r)
            worst += usd
        else:
            waits.append(r)
    for r in waits:
        print(f"  {_shown(r.file)} : attend, le budget du mois ne suffit pas.")
    if not fits:
        print(f"Dépensé ce mois-ci : {_money(spent)} sur {_money(cap)}, et {_money(engaged)} déjà engagés. Rien "
              "n'est envoyé.")
        return
    asked = structuring.quote(len(fits))
    month = f"Dépensé ce mois-ci : {_money(spent)} sur {_money(cap)}."
    if engaged:
        month = (f"Dépensé ou engagé ce mois-ci : {_money(spent + engaged)} sur {_money(cap)} "
                 f"(dont {_money(engaged)} déjà engagés).")
    print(f"\n{count(len(fits), 'rapport')} à mettre en forme : environ {_money(asked.usd)}, "
          f"{_money(asked.usd_max)} au plus. {month}")
    for r in fits:
        print(f"  {_shown(r.file)}")
    budget.check(structuring.BUDGET, engaged + worst)
    try:
        answer = input("Lancer ? (o/N) ")
    except EOFError:
        answer = ""
    if answer.strip().lower() != "o":
        print("Rien n'est envoyé.")
        return
    for r in fits:  # recorded before the sending: a cut one is looked for at the next run
        _set_report(db, r.file, r.sha256, r.key, r.zone, "submitted", sent=r.sent)
    requests = [(structuring.custom_id(r.sha256), r.params) for r in fits]
    try:
        batch_id = batch.submit(db, budget, backend, structuring.PURPOSE, structuring.BUDGET, requests, engaged + worst)
    except anthropic.APIStatusError as exc:
        if exc.status_code < 500:  # the request was turned down: nothing was created, no doubt to raise later
            for r in fits:
                _mark(db, r.sha256, "refused", "envoi refusé par l'API")
        raise
    with db.transaction() as conn:
        conn.executemany("UPDATE atlas_reports SET llm_batch_id = ? WHERE sha256 = ?",
                         [(batch_id, r.sha256) for r in fits])
    print("Envoyé. La mise en forme prend en général quelques minutes : relancez la commande ensuite.")


def _write_known_lists(db: Database, folder: Path, zones: set[str]) -> None:
    """In a subfolder, never taken for a brief; nothing is written through a file or a link of that name."""
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        print("  consignes/connus : ce n'est pas un dossier (fichier ou lien). Les listes des sites connus ne sont "
              "pas mises à jour : retirez-le, puis relancez.")
        return
    folder.mkdir(exist_ok=True)
    for zone in sorted(zones):
        with db.connect() as conn:
            text = research.known_list(conn, zone)
        try:
            _write(folder / f"{zone}.md", text)
        except OSError:
            print(f"  consignes/connus/{zone}.md : écriture impossible, liste non mise à jour.")


def _update_briefs(db: Database, atlas_dir: Path, products: list[AtlasProduct], today: date, wanted: int) -> None:
    """Removes the briefs whose report is in the map, then writes new ones up to `wanted` waiting."""
    folder = atlas_dir / "consignes"
    folder.mkdir(parents=True, exist_ok=True)
    rows = _report_rows(db)
    imported = [(r["product_key"], r["zone"], r["file"]) for r in rows if r["state"] == "imported"]
    waiting: set[str] = set()
    zones_waiting: set[str] = set()
    briefs = 0
    for path in sorted(folder.glob("*.md")):
        parts = re.fullmatch(rf"(?P<key>[a-z0-9_]+)-(?P<zone>{'|'.join(ZONES)})\.md", path.name)
        if not parts:
            continue
        content = _read(path)
        if content is None:  # something holds that name: no brief is written over it
            waiting.add(parts["key"])
            briefs += 1
            continue
        named = re.search(rf"rapports/({re.escape(path.stem)}-\d{{4}}-\d{{2}}-\d{{2}}\.md)",
                          content.decode("utf-8", errors="replace"))
        if named and any((key, zone) == (parts["key"], parts["zone"]) and file >= named[1]
                         for key, zone, file in imported):
            path.unlink()
            continue
        waiting.add(parts["key"])
        zones_waiting.add(parts["zone"])
        briefs += 1
    # A product with a brief waiting or a report not imported yet gets no other brief.
    known = {r["sha256"] for r in rows if r["state"] == "imported"}
    blocked = waiting | {r["product_key"] for r in rows if r["state"] == "submitted"}
    for path in (atlas_dir / "rapports").glob("*.md"):
        parts = REPORT_NAME.fullmatch(path.name)
        if not parts:
            continue
        raw = _read(path, quiet=True)
        if raw is None or hashlib.sha256(raw).hexdigest() not in known:
            blocked.add(parts["key"])
    written = 0
    for product in sorted(products, key=lambda p: p.priority):  # a stable sort: then the order of the list
        if briefs >= wanted:
            break
        if product.key in blocked or product.share_basis == research.SKIPPED_SHARE_BASIS:
            continue
        with db.connect() as conn:
            zones = research.next_zones(conn, product)
            if not zones:
                continue
            first = not conn.execute("SELECT 1 FROM atlas_reports WHERE product_key = ? AND state = 'imported'",
                                     (product.key,)).fetchone()
            text = research.render_brief(product, zones[0], research.makers(conn, zones[0], product.key), today, first)
        _write(folder / f"{product.key}-{zones[0]}.md", text)
        zones_waiting.add(zones[0])
        briefs += 1
        written += 1
    _write_known_lists(db, folder / "connus", zones_waiting)
    print(f"\nConsignes en attente : {briefs}, dont {count(written, 'nouvelle')} (dans {folder}).")


def _next(settings: Settings, wanted: int | None) -> None:
    """Collect, import, check, quote and send, then the briefs: each step is committed on its own."""
    _require_folder(settings)
    db = store.open_db(settings)
    names = _product_names(db)
    listed = load_products(settings.atlas_dir / "produits.yaml")
    products = [replace(p, names={**names[p.key], **p.names}) for p in listed if p.key in names]
    if len(products) < len(listed):
        print("La liste des produits a changé : lancez « ./bin/goulot atlas sync-products ».")
    for name in ("rapports", "structures", "consignes"):
        (settings.atlas_dir / name).mkdir(exist_ok=True)
    now = datetime.now(UTC)
    today = now.astimezone().date()
    budget = Budget(db, SystemClock())
    backend: MapBackend | None = None
    try:
        backend = _batch_backend(settings)
    except AtlasKeyMissing as exc:
        print(f"{exc}. Aucun envoi à l'IA cette fois.")
    if backend:
        _collect(db, budget, backend, settings.atlas_dir)
    _import_structures(db, settings.atlas_dir, names, today, now)
    ready = _check_reports(db, settings.atlas_dir, {p.key: p for p in products}, today)
    if ready and backend:
        try:
            _send(db, budget, backend, ready)
        except (BudgetExceeded, CircuitOpen) as exc:
            print(f"{exc} Rien n'est envoyé.")
        except API_ERRORS as exc:
            print(f"L'envoi a échoué ({type(exc).__name__}) : relancez la commande plus tard.")
    elif ready:
        print(f"{count(len(ready), 'rapport')} à envoyer dès que la clé sera là.")
    _update_briefs(db, settings.atlas_dir, products, today,
                   store.atlas_config()["wave_size"] if wanted is None else wanted)
    _check(settings)
