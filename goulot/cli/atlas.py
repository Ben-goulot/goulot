"""`goulot atlas …`: the commands of the world map. They work on the map's own base and private folder, never on
the app's base, so the working copy may run them once Goulot is installed."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime

from goulot.atlas import export as atlas_export
from goulot.atlas import series as atlas_series
from goulot.atlas import store
from goulot.atlas.products import load_products
from goulot.atlas.registries import us_epa
from goulot.atlas.text import count
from goulot.db.connection import Database
from goulot.net.allowlist import load_allowlist
from goulot.net.client import build_client
from goulot.security.secrets import get_secret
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


def _registries(settings: Settings) -> None:
    """One country so far (`--country us`, checked by the parser)."""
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


ACTIONS = {"sync-products": _sync_products, "status": _status, "export": _export, "check-series": _check_series,
           "registries": _registries}


def cmd_atlas(settings: Settings, args: argparse.Namespace) -> None:
    try:
        ACTIONS[args.atlas_action](settings)
    except (store.AtlasMissing, ValueError) as exc:
        sys.exit(str(exc))
