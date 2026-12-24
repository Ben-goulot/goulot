"""`goulot atlas …`: the commands of the world map. They work on the map's own base and private folder, never on
the app's base, so the working copy may run them once Goulot is installed."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import anthropic

from goulot.atlas import export as atlas_export
from goulot.atlas import research, store
from goulot.atlas import series as atlas_series
from goulot.atlas.products import AtlasProduct, load_products
from goulot.atlas.registries import ImportReport, gazetteer, us_epa
from goulot.atlas.text import count
from goulot.atlas.zones import ZONES
from goulot.cli import main as cli_main
from goulot.db.connection import Database, utcnow
from goulot.llm import batch
from goulot.llm.batch import AnthropicBatchBackend, BatchBackend, BatchResult
from goulot.llm.budget import Budget, BudgetExceeded, CircuitOpen
from goulot.llm.client import AtlasKeyMissing, build_atlas_client
from goulot.llm.validate import SchemaError, parse_json_output, validate_schema
from goulot.net.allowlist import load_allowlist
from goulot.net.client import build_client
from goulot.net.transport import AllowlistTransport
from goulot.security.clock import SystemClock
from goulot.security.secrets import MAP_KEY_NAME, SECRETS, get_secret, has_secret, masked, set_secret
from goulot.settings import Settings

# (state, label for one site, label for several)
SITE_STATES = (("pending", "à contrôler", "à contrôler"), ("ok", "validé", "validés"),
               ("failed", "en échec", "en échec"))


def _require_folder(settings: Settings) -> None:
    if not settings.atlas_dir.is_dir():
        sys.exit(f"Dossier de la carte introuvable : {settings.atlas_dir} (copiez-y le dépôt privé, ou réglez "
                 "GOULOT_ATLAS_DIR).")


def _sync_products(settings: Settings) -> None:
    _require_folder(settings)
    products = load_products(settings.atlas_dir / "produits.yaml")  # a refused list creates nothing
    db = store.open_db(settings, create=True)
    with db.transaction() as conn:
        result = store.sync_products(conn, products, datetime.now(UTC))
    print(f"Produits : {count(result.added, 'ajouté')}, {count(result.updated, 'modifié')}, "
          f"{count(result.unchanged, 'inchangé')}")
    if result.missing:
        print(f"Plus dans la liste, gardés dans la carte : {', '.join(result.missing)}.")
    client = build_client(load_allowlist(settings.config_dir))
    try:
        unanswered = store.fill_names(db, client)
    finally:
        client.close()
    if unanswered:
        print(f"Wikidata n'a pas répondu pour : {', '.join(unanswered)}. Les noms manquants seront redemandés au "
              "prochain passage.")


def _status(settings: Settings) -> None:
    with store.open_db(settings).connect() as conn:
        products = conn.execute("SELECT COUNT(*) FROM atlas_products").fetchone()[0]
        sources = conn.execute("SELECT COUNT(*) FROM atlas_sources").fetchone()[0]
        states = dict(conn.execute("SELECT check_state, COUNT(*) FROM atlas_sites WHERE merged_into IS NULL "
                                   "GROUP BY check_state").fetchall())
    counts = [(states.get(state, 0), one, several) for state, one, several in SITE_STATES]
    sites = ", ".join(f"{n} {several if n > 1 else one}" for n, one, several in counts)
    print(f"Produits : {products}\nSites : {sites}\nSources : {sources}\nPart placée : inconnue")


def _export(settings: Settings) -> None:
    db = store.open_db(settings)
    _require_folder(settings)
    out = settings.atlas_dir / "export"
    with db.transaction() as conn:  # one state of the base for every section
        manifest = atlas_export.export(conn, out, datetime.now(UTC))
    print(f"Carte exportée dans {out} : {count(manifest.products, 'produit')}, {count(manifest.sites, 'site')}, "
          f"{count(manifest.sources, 'source')}.")


def _dates(check: atlas_series.SeriesCheck) -> str:
    if check.last_date is None:
        return "dates inconnues"
    if check.first_date is None:
        return f"jusqu'au {check.last_date:%d/%m/%Y}"
    return f"du {check.first_date:%d/%m/%Y} au {check.last_date:%d/%m/%Y}"


def _product_names(db: Database) -> dict[str, dict[str, str]]:
    """The names of the map's products; the command stops on an empty list."""
    with db.connect() as conn:
        names = {r["key"]: json.loads(r["names_json"]) for r in
                 conn.execute("SELECT key, names_json FROM atlas_products ORDER BY key")}
    if not names:
        sys.exit("La carte ne contient aucun produit. Lancez d'abord « ./bin/goulot atlas sync-products ».")
    return names


def _check_series(settings: Settings) -> None:
    db = store.open_db(settings)
    names = _product_names(db)
    client = build_client(load_allowlist(settings.config_dir))
    try:
        checks = atlas_series.check_series(db, client, get_secret, datetime.now(UTC),
                                           lambda line: print(line, flush=True))
    finally:
        client.close()
    readable = sum(c.status == atlas_series.OK for c in checks)
    waiting = sum(c.status in (atlas_series.NOT_WIRED, atlas_series.FORMAT) for c in checks)
    print(f"\nSéries : {count(readable, 'lisible')}, {waiting} à brancher, "
          f"{len(checks) - readable - waiting} sans donnée.")
    for key, product_names in names.items():
        mine = sorted((c for c in checks if c.product_key == key), key=lambda c: (c.rank, c.source, c.series))
        if mine:
            print(product_names.get("fr", key))
        for c in mine:
            print(f"  rang {c.rank} · {c.source} · {c.series} · {c.status} · {_dates(c)}")


def _several(n: int, one: str, several: str) -> str:
    """For words that take their plural together; thousands apart, as written in French."""
    return f"{n:,} {several if n > 1 else one}".replace(",", " ")


def _directory(settings: Settings, registry: str, country: str) -> None:
    """A registry of installations: its file is read, then confirms the sites of the country already on the map."""
    db = store.open_db(settings)
    source = store.map_source(registry)
    print(f"Lecture du registre des installations ({country})…", flush=True)
    allowlist = store.map_allowlist()
    # Its file is larger than the usual cap: this command alone raises it, to the source's own.
    client = build_client(allowlist, transport=AllowlistTransport(allowlist, max_bytes=source["max_mb"] * 1024 * 1024))
    try:
        read = gazetteer.import_gazetteer(db, client, registry, datetime.now(UTC))
    finally:
        client.close()
    with db.transaction() as conn:
        done = gazetteer.confirm_country(conn, registry, datetime.now(UTC))
    kept = _several(read.kept, "installation retenue", "installations retenues")
    total = f"{read.read:,}".replace(",", " ")
    line = f"{country} : {kept} sur {total} ; "
    if done.sites:
        line += (f"{_several(done.confirmed, 'site confirmé', 'sites confirmés')}, "
                 f"{_several(done.precised, 'position précisée', 'positions précisées')}")
    else:
        line += "aucun site de ce pays sur la carte pour l'instant, la liste est prête pour les prochains imports"
    if read.unreadable:
        line += f" ; {_several(read.unreadable, 'ligne illisible', 'lignes illisibles')}"
    print(line + ".")


def _us_registry(settings: Settings) -> None:
    db = store.open_db(settings)
    _product_names(db)
    print("Lecture du registre américain des usines chimiques : comptez environ cinq minutes.", flush=True)
    client = build_client(store.map_allowlist())
    try:
        report = us_epa.import_us(db, client, datetime.now(UTC), lambda line: print(line, flush=True))
    finally:
        client.close()
    gone = "qui ne déclarent plus leur produit" if report.gone > 1 else "qui ne déclare plus son produit"
    print(f"\nSites : {count(report.created, 'créé')}, {count(report.completed, 'complété')}, "
          f"{count(report.unchanged, 'inchangé')}, {report.gone} {gone}.")
    if report.errors:
        print("Erreurs :")
        for error in report.errors:
            print(f"  {error}")


def _registries(settings: Settings, country: str) -> None:
    """`country` is one of the parser's choices."""
    if country == "us":
        _us_registry(settings)
    elif country == "ca":
        _directory(settings, "npri", "Canada")
    elif country == "au":
        _directory(settings, "npi", "Australie")
    else:
        print("Le portail européen est en panne : à réessayer plus tard.")


def _set_key(settings: Settings) -> None:
    """The map's AI key, typed masked like in `goulot setup`, which does not ask for it."""
    spec = next(s for s in SECRETS if s.name == MAP_KEY_NAME)
    state = "déjà configuré" if has_secret(spec.name) else "absent"
    value = cli_main._ask_secret(f"{spec.label} [{state}]")
    if not value:
        print("Rien à enregistrer.")
        return
    set_secret(spec.name, value)
    print(f"  Enregistré ({masked(value)}).")
    cli_main._test_anthropic(settings, value, "goulot-carte")


# --- atlas next -------------------------------------------------------------------------------------------
# `<product key>-<zone>-<day>.md`: neither a key nor a zone holds a hyphen.
REPORT_NAME = re.compile(rf"(?P<key>[a-z0-9_]+)-(?P<zone>{'|'.join(ZONES)})-(?P<day>\d{{4}}-\d{{2}}-\d{{2}})\.md")


@dataclass(frozen=True)
class _Ready:
    """A report that passes the checks, with its request."""

    file: str
    key: str
    zone: str
    sha256: str
    params: dict[str, Any]


def _batch_backend(settings: Settings) -> BatchBackend:
    """The Batch API on the map's own key; `AtlasKeyMissing` without it."""
    return AnthropicBatchBackend(build_atlas_client(load_allowlist(settings.config_dir)))


def _set_report(db: Database, file: str, sha256: str, key: str, zone: str, state: str, batch_id: str | None = None,
                message: str = "") -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO atlas_reports (sha256, file, product_key, zone, state, llm_batch_id, message, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (sha256) DO UPDATE SET file = excluded.file, "
            "product_key = excluded.product_key, zone = excluded.zone, state = excluded.state, "
            "llm_batch_id = excluded.llm_batch_id, message = excluded.message, recorded_at = excluded.recorded_at",
            (sha256, file, key, zone, state, batch_id, message, utcnow()))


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
        try:
            found.add(str(json.loads(path.read_text(encoding="utf-8"))["report_sha256"]))
        except (OSError, ValueError, KeyError, TypeError):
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


def _store_answer(db: Database, atlas_dir: Path, row: dict[str, Any], result: BatchResult) -> None:
    """The answer is written to `structures/` before anything is imported."""
    problem = _answer_problem(result)
    output: dict[str, Any] = {}
    if problem is None:
        message = result.message or {}
        try:
            output = validate_schema(research.SCHEMA, parse_json_output(list(message.get("content") or [])))
        except SchemaError:
            problem = "la réponse de l'IA n'a pas le format attendu"
    if problem:
        _mark(db, row["sha256"], "refused", problem)
        print(f"  {row['file']} : {problem}. Le rapport reste à envoyer.")
        return
    with db.connect() as conn:
        identities = research.known_identities(conn, row["zone"], row["recorded_at"])
    cited = research.cited_known_ids(output)
    record = {"report": row["file"], "report_sha256": row["sha256"], "model": message.get("model"),
              "message_id": message.get("id"), "output": output,
              "known": {str(number): identity for number, identity in identities.items() if number in cited}}
    path = _structure_path(atlas_dir, row["file"])
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    partial.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(partial, path)
    _mark(db, row["sha256"], "structured")


def _forget_lost_sendings(db: Database) -> None:
    """A sending cut before its batch was known cannot be followed: it is asked again, and said."""
    with db.connect() as conn:
        pending = conn.execute("SELECT 1 FROM llm_batches WHERE purpose = ? AND status = 'submitted'",
                               (research.PURPOSE,)).fetchone()
    if pending:
        return  # its batch may be that one: its answers will say
    for row in _report_rows(db):
        if row["state"] == "submitted" and row["llm_batch_id"] is None:
            _mark(db, row["sha256"], "refused", "envoi interrompu")
            print(f"  {row['file']} : envoi interrompu. Avant de confirmer un nouvel envoi, vérifiez dans la console "
                  "Anthropic (espace « goulot-carte ») qu'aucun lot n'est déjà parti.")


def _collect(db: Database, budget: Budget, backend: BatchBackend, atlas_dir: Path) -> None:
    """Answers of the ended batches. A batch already billed but not written is read again, never billed again."""
    with db.connect() as conn:
        status = dict(conn.execute("SELECT id, status FROM llm_batches WHERE purpose = ?",
                                   (research.PURPOSE,)).fetchall())
    waiting = [r for r in _report_rows(db) if r["state"] == "submitted"]
    batches = {r["llm_batch_id"] for r in waiting if r["llm_batch_id"]}
    batches |= {batch_id for batch_id, state in status.items() if state == "submitted"}
    for batch_id in sorted(batches):
        try:
            if status.get(batch_id) == "collected":
                results = backend.results(batch_id) if backend.ended(batch_id) else None
            else:
                results = batch.collect(db, budget, backend, batch_id, research.PURPOSE, research.BUDGET)
        except anthropic.NotFoundError:  # the API keeps answers for 29 days
            for row in waiting:
                if row["llm_batch_id"] == batch_id:
                    _mark(db, row["sha256"], "refused", "réponse plus disponible chez Anthropic")
                    print(f"  {row['file']} : réponse plus disponible. Le rapport reste à envoyer.")
            continue
        if results is None:
            print("Mise en forme encore en cours : relancez la commande un peu plus tard.")
            continue
        sent = {research.custom_id(r["sha256"]): r for r in _report_rows(db)
                if r["state"] == "submitted" and r["llm_batch_id"] in (batch_id, None)}
        for result in results:
            if result.custom_id in sent:
                _store_answer(db, atlas_dir, sent.pop(result.custom_id), result)
        for row in sent.values():
            if row["llm_batch_id"] == batch_id:
                _mark(db, row["sha256"], "refused", "aucune réponse")
                print(f"  {row['file']} : aucune réponse de l'API. Le rapport reste à envoyer.")
    _forget_lost_sendings(db)


def _summary(name: str, report: ImportReport) -> None:
    print(f"{name} importé : {count(report.created, 'site créé')}, {count(report.completed, 'complété')}, "
          f"{count(report.unchanged, 'inchangé')}, {count(report.capacities, 'capacité')}, "
          f"{report.rejected} refus.")
    for error in report.errors:
        print(f"  {error}")


def _import_one(db: Database, atlas_dir: Path, path: Path, names: dict[str, dict[str, str]], today: date,
                now: datetime) -> None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        name, sha256 = str(record["report"]), str(record["report_sha256"])
        output = validate_schema(research.SCHEMA, record["output"])
        known = dict(record.get("known") or {})
    except (OSError, ValueError, KeyError, TypeError):  # SchemaError is a ValueError
        print(f"  structures/{path.name} : fichier illisible ou hors format, rien n'est importé. Supprimez-le pour "
              "renvoyer le rapport.")
        return
    if any(r["sha256"] == sha256 and r["state"] == "imported" for r in _report_rows(db)):
        return
    parts = REPORT_NAME.fullmatch(name)
    if not parts or parts["key"] not in names:
        print(f"  {path.name} : produit absent de la carte ; lancez « ./bin/goulot atlas sync-products ».")
        return
    report = atlas_dir / "rapports" / name
    raw = report.read_bytes() if report.is_file() else b""
    if hashlib.sha256(raw).hexdigest() != sha256:
        print(f"  {path.name} : le rapport {name} manque ou a changé depuis sa mise en forme, rien n'est importé.")
        return
    try:
        _, sources = research.read_session_report(raw.decode("utf-8"), today)
    except (research.ReportError, UnicodeDecodeError) as exc:
        print(f"  {name} : {exc}. Rien n'est importé.")
        return
    with db.transaction() as conn:  # the values and the state of the report together: never imported twice
        resolved = research.resolve_known_ids(conn, output, known)
        done = research.import_structured(conn, resolved, sources, parts["key"], parts["zone"], sha256, now)
        conn.execute(
            "INSERT INTO atlas_reports (sha256, file, product_key, zone, state, recorded_at) VALUES "
            "(?, ?, ?, ?, 'imported', ?) ON CONFLICT (sha256) DO UPDATE SET state = 'imported', message = ''",
            (sha256, name, parts["key"], parts["zone"], utcnow()))
    _summary(name, done)


def _import_structures(db: Database, atlas_dir: Path, names: dict[str, dict[str, str]], today: date,
                       now: datetime) -> None:
    """In the order of the reports' days, so that a rebuilt map is built as it first was."""
    for path in sorted((atlas_dir / "structures").glob("*.json"), key=lambda p: (p.stem[-10:], p.stem)):
        _import_one(db, atlas_dir, path, names, today, now)


def _params(db: Database, product: AtlasProduct, zone: str, text: str, sources: list[research.ReportSource],
            keys: list[str]) -> dict[str, Any]:
    with db.connect() as conn:
        known = research.known_sites(conn, zone)
    return research.structure_params(product, zone, text, research.reference_lines(sources), known, keys)


def _check_reports(db: Database, atlas_dir: Path, products: dict[str, AtlasProduct], today: date) -> list[_Ready]:
    """Reads the reports not paid for yet and says which to correct, and where."""
    paid = _structured_shas(atlas_dir)
    rows = _report_rows(db)
    states = {r["sha256"]: r for r in rows}
    in_flight = {r["file"] for r in rows if r["state"] == "submitted"}
    ready: dict[str, _Ready] = {}
    for path in sorted((atlas_dir / "rapports").glob("*.md")):
        parts = REPORT_NAME.fullmatch(path.name)
        if not parts or parts["key"] not in products:
            print(f"  {path.name} : nom ou produit inconnu (attendu : produit-zone-AAAA-MM-JJ.md).")
            continue
        raw = path.read_bytes()
        sha256 = hashlib.sha256(raw).hexdigest()
        state = states.get(sha256, {}).get("state")
        if sha256 in paid or state in ("imported", "submitted") or path.name in in_flight:
            continue
        try:
            text, sources = research.read_session_report(raw.decode("utf-8"), today)
            params = _params(db, products[parts["key"]], parts["zone"], text, sources, sorted(products))
            if research.worst_case_usd(params) > research.USD_MAX_PER_REPORT:
                raise research.ReportError(1, "rapport et liste des sites connus trop longs pour le plafond d'un envoi")
        except (research.ReportError, UnicodeDecodeError) as exc:
            said = str(exc) if isinstance(exc, research.ReportError) else "fichier qui n'est pas en UTF-8"
            print(f"  À corriger : {path.name}, {said}.")
            _set_report(db, path.name, sha256, parts["key"], parts["zone"], "refused", message=said)
            continue
        if state == "refused" and states[sha256]["message"]:  # why a report that reads well is asked again
            print(f"  {path.name}, dernier essai : {states[sha256]['message']}.")
        ready[sha256] = _Ready(path.name, parts["key"], parts["zone"], sha256, params)
    return list(ready.values())


def _money(usd: float) -> str:
    return f"{usd:.2f}".replace(".", ",") + " $"


def _send(db: Database, budget: Budget, backend: BatchBackend, ready: list[_Ready]) -> None:
    """One Batch for all of them, after the quote and the user's « o »."""
    asked = research.quote(len(ready))
    worst = sum(research.worst_case_usd(r.params) for r in ready)
    print(f"\n{count(len(ready), 'rapport')} à mettre en forme : environ {_money(asked.usd)}, "
          f"{_money(asked.usd_max)} au plus. Dépensé ce mois-ci : {_money(budget.spent(research.BUDGET))} sur "
          f"{_money(budget.cap(research.BUDGET))}.")
    for r in ready:
        print(f"  {r.file}")
    budget.check(research.BUDGET, worst)
    try:
        answer = input("Lancer ? (o/N) ")
    except EOFError:
        answer = ""
    if answer.strip().lower() != "o":
        print("Rien n'est envoyé.")
        return
    for r in ready:  # recorded before the sending: a cut one is seen at the next run
        _set_report(db, r.file, r.sha256, r.key, r.zone, "submitted")
    requests = [(research.custom_id(r.sha256), r.params) for r in ready]
    try:
        batch_id = batch.submit(db, budget, backend, research.PURPOSE, research.BUDGET, requests, worst)
    except anthropic.APIStatusError as exc:
        if exc.status_code < 500:  # the request was turned down: nothing was created, no doubt to raise later
            for r in ready:
                _mark(db, r.sha256, "refused", "envoi refusé par l'API")
        raise
    with db.transaction() as conn:
        conn.executemany("UPDATE atlas_reports SET llm_batch_id = ? WHERE sha256 = ?",
                         [(batch_id, r.sha256) for r in ready])
    print("Envoyé. La mise en forme prend en général quelques minutes : relancez la commande ensuite.")


def _update_briefs(db: Database, atlas_dir: Path, products: list[AtlasProduct], today: date, wanted: int) -> None:
    """Removes the briefs whose report is in the map, then writes new ones up to `wanted` waiting."""
    folder = atlas_dir / "consignes"
    folder.mkdir(parents=True, exist_ok=True)
    rows = _report_rows(db)
    imported = [(r["product_key"], r["zone"], r["file"]) for r in rows if r["state"] == "imported"]
    waiting: set[str] = set()
    briefs = 0
    for path in sorted(folder.glob("*.md")):
        parts = re.fullmatch(rf"(?P<key>[a-z0-9_]+)-(?P<zone>{'|'.join(ZONES)})\.md", path.name)
        if not parts:
            continue
        named = re.search(rf"rapports/({re.escape(path.stem)}-\d{{4}}-\d{{2}}-\d{{2}}\.md)",
                          path.read_text(encoding="utf-8", errors="replace"))
        if named and any((key, zone) == (parts["key"], parts["zone"]) and file >= named[1]
                         for key, zone, file in imported):
            path.unlink()
            continue
        waiting.add(parts["key"])
        briefs += 1
    # A product with a brief waiting or a report not imported yet gets no other brief.
    known = {r["sha256"] for r in rows if r["state"] == "imported"}
    blocked = waiting | {r["product_key"] for r in rows if r["state"] == "submitted"}
    for path in (atlas_dir / "rapports").glob("*.md"):
        parts = REPORT_NAME.fullmatch(path.name)
        if parts and hashlib.sha256(path.read_bytes()).hexdigest() not in known:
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
            text = research.render_brief(product, zones[0], research.known_sites(conn, zones[0]), today, first)
        (folder / f"{product.key}-{zones[0]}.md").write_text(text, encoding="utf-8")
        briefs += 1
        written += 1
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
    backend: BatchBackend | None = None
    try:
        backend = _batch_backend(settings)
    except AtlasKeyMissing as exc:
        print(f"{exc}. Aucun envoi à l'IA cette fois.")
    if backend:
        try:
            _collect(db, budget, backend, settings.atlas_dir)
        except anthropic.APIError as exc:
            print(f"L'API n'a pas répondu ({type(exc).__name__}) : relancez plus tard.")
    _import_structures(db, settings.atlas_dir, names, today, now)
    ready = _check_reports(db, settings.atlas_dir, {p.key: p for p in products}, today)
    if ready and backend:
        try:
            _send(db, budget, backend, ready)
        except (BudgetExceeded, CircuitOpen) as exc:
            print(f"{exc} Rien n'est envoyé.")
        except anthropic.APIError as exc:
            print(f"L'envoi a échoué ({type(exc).__name__}) : relancez la commande plus tard.")
    elif ready:
        print(f"{count(len(ready), 'rapport')} à envoyer dès que la clé sera là.")
    _update_briefs(db, settings.atlas_dir, products, today,
                   store.atlas_config()["wave_size"] if wanted is None else wanted)


ACTIONS = {"sync-products": _sync_products, "status": _status, "export": _export, "check-series": _check_series,
           "set-key": _set_key}


def cmd_atlas(settings: Settings, args: argparse.Namespace) -> None:
    try:
        if args.atlas_action == "registries":
            _registries(settings, args.country)
        elif args.atlas_action == "next":
            _next(settings, args.count)
        else:
            ACTIONS[args.atlas_action](settings)
    except (store.AtlasMissing, ValueError) as exc:
        sys.exit(str(exc))
