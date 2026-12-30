"""`goulot atlas …`: the commands of the world map. They work on the map's own base and private folder, never on
the app's base, so the working copy may run them once Goulot is installed. The installed app refuses them: the map's
private folder is beside the working copy, and a release folder is deleted a few versions later."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from datetime import UTC, datetime

from goulot.atlas import checks, flows, shares, store
from goulot.atlas import export as atlas_export
from goulot.atlas import series as atlas_series
from goulot.atlas.plants import confirmed_sites
from goulot.atlas.products import load_products
from goulot.atlas.registries import RegistryError, gazetteer, us_cdr, us_epa
from goulot.atlas.text import count, one_line
from goulot.chain.geo import load_borders
from goulot.cli import main as cli_main
from goulot.cli import updates
from goulot.db.connection import Database
from goulot.net.allowlist import load_allowlist
from goulot.net.client import build_client
from goulot.net.transport import AllowlistTransport
from goulot.security.secrets import MAP_KEY_NAME, SECRETS, get_secret, has_secret, masked, set_secret
from goulot.settings import Settings

# (state, label for one site, label for several)
SITE_STATES = (("pending", "à contrôler", "à contrôler"), ("ok", "validé", "validés"),
               ("failed", "en échec", "en échec"))
# Reasons of a failure, as said to the user.
REASONS = {"no_reliable_source": "aucune source fiable", "wrong_country": "mauvais pays",
           "far_offshore": "trop loin en mer", "unit_unknown": "capacité sans unité comparable",
           checks.REVIEW_ERROR: "erreur vue à la relecture"}
MAX_FAILURE_LINES = 20
# What a share is a share of, and where it is missing, as said to the user.
SHARE_OF = {"capacity": "de la capacité mondiale", "production": "de la production mondiale",
            "intake": "de la capacité de raffinage mondiale"}
ZONE_LABELS = {"china": "la Chine", "asia_other": "l'Asie hors Chine", "middle_east": "le Moyen-Orient",
               "europe": "l'Europe", "americas": "les Amériques", "rest_of_world": "le reste du monde"}
OLD_CHECKS = "Contrôles anciens : lancez « ./bin/goulot atlas check » avant de lire les parts."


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


def _percent(value: float) -> str:
    """One decimal at most, written the French way."""
    return f"{value:.1f}".removesuffix(".0").replace(".", ",") + " %"


def _below(value: float, target: int) -> float:
    """A share short of its target, rounded down to the tenth: it never reads as the target."""
    return min(math.floor(value * 10 + 1e-9), target * 10 - 1) / 10


def _share_line(found: shares.Coverage, name: str) -> str:
    share, target = found.share, f"(objectif {found.target_pct} %)"
    aside = _several(share.set_aside, "usine mise de côté", "usines mises de côté") + " faute de conversion"
    if share.placed_pct is None:
        if share.world is not None:  # the total is there: nothing could be counted against it
            return f"{name} : part inconnue, {aside} {target}"
        line = f"{name} : part inconnue, pas de total mondial utilisable {target}"
    else:
        pct = share.placed_pct
        if found.target_pct is not None and pct < found.target_pct:
            pct = _below(pct, found.target_pct)
        line = f"{name} : {_percent(pct)} {SHARE_OF[share.basis]} placée en {share.year} {target}"
        line += f", il manque surtout {ZONE_LABELS[found.missing_zone]}" if found.missing_zone else ""
    return line + (f" ; {aside}" if share.set_aside else "")


def _share_lines(conn: sqlite3.Connection) -> list[str]:
    """One line per product that has a target, then one for all the others."""
    names = {r["key"]: json.loads(r["names_json"]).get("fr", r["key"]) for r in
             conn.execute("SELECT key, names_json FROM atlas_products")}
    lines, others, known = [], 0, 0
    for found in shares.coverage_report(conn):
        if found.target_pct is None:
            others += 1
            known += found.share.placed_pct is not None
        else:
            name = one_line(names[found.share.product_key], 80)
            lines.append(_share_line(found, name[:1].upper() + name[1:]))
    if others:
        word = _several(others, "autre produit", "autres produits")
        lines.append(f"{word} : {known} avec une part connue.")
    return lines


def _status(settings: Settings) -> None:
    with store.open_db(settings).connect() as conn:
        products = conn.execute("SELECT COUNT(*) FROM atlas_products").fetchone()[0]
        sources = conn.execute("SELECT COUNT(*) FROM atlas_sources").fetchone()[0]
        states = dict(conn.execute("SELECT check_state, COUNT(*) FROM atlas_sites WHERE merged_into IS NULL "
                                   "GROUP BY check_state").fetchall())
        confirmed = confirmed_sites(conn)
        unconfirmed = sum(row[0] not in confirmed
                          for row in conn.execute("SELECT id FROM atlas_sites WHERE merged_into IS NULL"))
        share_lines = _share_lines(conn)
        if shares.has_old_notes(conn):
            share_lines.insert(0, OLD_CHECKS)
    counts = [(states.get(state, 0), one, several) for state, one, several in SITE_STATES]
    sites = ", ".join(f"{n} {several if n > 1 else one}" for n, one, several in counts)
    if unconfirmed:
        said = "déclarés" if unconfirmed > 1 else "déclaré"
        sites += f", dont {unconfirmed} à confirmer ({said} par une seule source, sans volume)"
    print("\n".join([f"Produits : {products}", f"Sites : {sites}", f"Sources : {sources}", *share_lines]))


def _export(settings: Settings) -> None:
    db = store.open_db(settings)
    _require_folder(settings)
    out = settings.atlas_dir / "export"
    with db.transaction() as conn:  # one state of the base for every section
        manifest = atlas_export.export(conn, out, datetime.now(UTC))
        old = shares.has_old_notes(conn)
    print(f"Carte exportée dans {out} : {count(manifest.products, 'produit')}, {count(manifest.sites, 'site')}, "
          f"{count(manifest.sources, 'source')}.")
    if old:
        print(OLD_CHECKS)


def _flows(settings: Settings) -> None:
    """Who sells to whom, product by product, for the latest complete year."""
    db = store.open_db(settings)
    _require_folder(settings)
    names = _product_names(db)
    products = load_products(settings.atlas_dir / "produits.yaml")
    listed = [p for p in products if p.key in names]
    coded = [p for p in listed if p.hs]
    year = flows.latest_complete_year(datetime.now(UTC).date())
    print(f"Flux douaniers de {year} : {count(len(coded), 'produit')} à demander.", flush=True)
    client = build_client(store.map_allowlist())
    try:
        for product in coded:
            name = one_line(names[product.key].get("fr", product.key), 80)
            missing: list[str] = []
            try:
                with db.connect() as conn:
                    found = flows.import_flows(conn, client, product, year, missing=missing)
            except ValueError as exc:  # a refused code: the other products are still asked
                print(f"{name} : {exc}")
                continue
            print(f"{name} : {found} flux en {year}" if found else f"{name} : aucun flux lu pour {year}, inconnu",
                  flush=True)
            for line in missing:
                print(f"  {line}")
    finally:
        client.close()
    if absent := [p.names.get("fr", p.key) for p in products if p.key not in names]:
        print("Pas encore sur la carte (lancez « ./bin/goulot atlas sync-products ») : "
              f"{', '.join(one_line(name, 80) for name in absent)}.")
    if without := len(listed) - len(coded):
        print(f"Sans code douanier, non demandés : {count(without, 'produit')}.")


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


def _thousands(n: int) -> str:
    """Thousands apart, as written in French."""
    return f"{n:,}".replace(",", " ")


def _several(n: int, one: str, several: str) -> str:
    """For words that take their plural together."""
    return f"{_thousands(n)} {several if n > 1 else one}"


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
    line = f"{country} : {kept} sur {_thousands(read.read)} ; "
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
    print("Lecture du registre américain des usines chimiques : comptez de cinq à quinze minutes.", flush=True)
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
    _us_volumes(settings, db)


def _us_volumes(settings: Settings, db: Database) -> None:
    """The volumes of the file the user unpacked; without it, or when it cannot be read, it is said and no more."""
    try:
        read = us_cdr.import_cdr(db, settings.atlas_dir, datetime.now(UTC))
    except RegistryError as exc:
        print(exc)
        return
    if read is None:
        print("Volumes américains : aucun produit de la liste n'est suivi.")
        return
    print(f"Volumes américains (CDR {read.folder}, année {read.year}) : "
          f"{_several(read.products, 'produit', 'produits')}, {_several(read.plants, 'usine', 'usines')} dont "
          f"{_thousands(read.published)} avec un volume publié ; {_several(read.created, 'nouvelle', 'nouvelles')}.")
    aside = [(read.secret, "déclaration sans usine nommée", "déclarations sans usine nommée"),
             (read.unreadable, "volume illisible", "volumes illisibles"),
             (read.other_source, "volume déjà donné par une autre source", "volumes déjà donnés par une autre source")]
    if said := [_several(n, one, several) for n, one, several in aside if n]:
        print(f"Mis de côté : {', '.join(said)}.")


def _out_of_line(conn: sqlite3.Connection, names: dict[str, str]) -> list[str]:
    """One line per figure out of line whose site nobody has found right yet."""
    lines = []
    for capacity, times in checks.out_of_line(conn).items():
        row = conn.execute(
            "SELECT c.product_key, s.name, s.country_iso2 FROM atlas_capacities c JOIN atlas_sites s "
            "ON s.id = c.site_id WHERE c.id = ? AND NOT EXISTS (SELECT 1 FROM atlas_reviews r "
            "WHERE r.site_id = s.id AND r.verdict = 'ok')", (capacity,)).fetchone()
        if row:
            product = one_line(names.get(row["product_key"], row["product_key"]), 80)
            lines.append(f"{product} : {one_line(row['name'], 60)} ({one_line(row['country_iso2'], 2)}), "
                         f"{times} fois le suivant")
    return sorted(lines)


def _say_checks(report: checks.CheckReport, names: dict[str, str], odd: list[str]) -> None:
    failed = len({f.site_id for f in report.failed if f.code in (*checks.SITE_CODES, checks.REVIEW_ERROR)})
    over = len(report.over_total)
    aside = sum(f.code == "unit_unknown" for f in report.failed)
    capacities = f", {_several(aside, 'capacité écartée', 'capacités écartées')}" if aside else ""
    listed = f" ({', '.join(names.get(key, key) for key in report.over_total)})" if over else ""
    print(f"\nContrôles : {_several(report.ok, 'site validé', 'sites validés')}, {failed} en échec{capacities}, "
          f"{_several(len(report.duplicates), 'doublon probable', 'doublons probables')}, "
          f"{_several(over, 'produit', 'produits')} au-dessus du total mondial{listed}.")
    if odd:
        print(f"Volumes hors norme, à relire en premier : {len(odd)}")
        for line in odd:
            print(f"  {line}")
    if report.contradictions or report.unknown_status:
        print(f"À revoir : {_several(report.contradictions, 'site', 'sites')} avec une contradiction, "
              f"{_several(report.unknown_status, 'site', 'sites')} à l'état non précisé.")
    if not report.positions_checked:
        print("Positions non contrôlées : le fichier des frontières manque.")
    if report.failed:
        print("Échecs :")
    for f in report.failed[:MAX_FAILURE_LINES]:  # sorted by reason
        print(f"  {REASONS[f.code]} : site {f.site_id} « {one_line(f.name, 60)} » ({one_line(f.country_iso2, 2)}), "
              f"{one_line(f.detail, 120)}")
    if (more := len(report.failed) - MAX_FAILURE_LINES) > 0:
        print(f"  … et {_several(more, 'autre', 'autres')}.")


def _check(settings: Settings) -> None:
    """The map's checks; also run at the end of the commands that bring sites in."""
    db = store.open_db(settings)
    try:
        with db.transaction() as conn:
            report = checks.run_checks(conn, load_borders(), datetime.now(UTC))
        with db.connect() as conn:
            names = {r["key"]: json.loads(r["names_json"]).get("fr", r["key"]) for r in
                     conn.execute("SELECT key, names_json FROM atlas_products")}
            odd = _out_of_line(conn, names)
    except sqlite3.Error as exc:
        print(f"La carte n'a pas pu enregistrer les contrôles ({one_line(exc, 200)}). Rien n'est perdu : relancez "
              "`./bin/goulot atlas check`.")
        return
    _say_checks(report, names, odd)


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
        return
    _check(settings)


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


ACTIONS = {"sync-products": _sync_products, "status": _status, "export": _export, "check-series": _check_series,
           "set-key": _set_key, "check": _check, "flows": _flows}


def cmd_atlas(settings: Settings, args: argparse.Namespace) -> None:
    updates._require_workcopy()
    try:
        if args.atlas_action == "registries":
            _registries(settings, args.country)
        elif args.atlas_action == "next":
            from goulot.cli import atlas_next  # it reads this module's helpers

            atlas_next._next(settings, args.count)
        else:
            ACTIONS[args.atlas_action](settings)
    except (store.AtlasMissing, ValueError) as exc:
        sys.exit(str(exc))
