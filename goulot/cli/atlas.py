"""`goulot atlas …`: the commands of the world map. They work on the map's own base and private folder, never on
the app's base, so the working copy may run them once Goulot is installed."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from goulot.atlas import export as atlas_export
from goulot.atlas import store
from goulot.atlas.products import load_products
from goulot.net.allowlist import load_allowlist
from goulot.net.client import build_client
from goulot.settings import Settings

SITE_STATES = (("pending", "à contrôler"), ("ok", "validés"), ("failed", "en échec"))


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n > 1 else ''}"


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
    print(f"Produits : {_count(result.added, 'ajouté')}, {_count(result.updated, 'modifié')}, "
          f"{_count(result.unchanged, 'inchangé')}")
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
        states = dict(conn.execute("SELECT check_state, COUNT(*) FROM atlas_sites GROUP BY check_state").fetchall())
    sites = ", ".join(f"{states.get(state, 0)} {label}" for state, label in SITE_STATES)
    print(f"Produits : {products}\nSites : {sites}\nSources : {sources}\nPart placée : inconnue")


def _export(settings: Settings) -> None:
    db = store.open_db(settings)
    _require_folder(settings)
    out = settings.atlas_dir / "export"
    with db.transaction() as conn:  # one state of the base for every section
        manifest = atlas_export.export(conn, out, datetime.now(UTC))
    print(f"Carte exportée dans {out} : {_count(manifest.products, 'produit')}, {_count(manifest.sites, 'site')}, "
          f"{_count(manifest.sources, 'source')}.")


ACTIONS = {"sync-products": _sync_products, "status": _status, "export": _export}


def cmd_atlas(settings: Settings, args: argparse.Namespace) -> None:
    try:
        ACTIONS[args.atlas_action](settings)
    except (store.AtlasMissing, ValueError) as exc:
        sys.exit(str(exc))
