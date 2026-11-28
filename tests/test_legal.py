"""Legal notices of the suppliers of Ma chaîne (28 November 2026): the public bulletin read in full, matched on the
Mac, explained, counted in the personal verdict when certain, announced without a word of private data. Fictitious
notices with the structure of the real ones (checked on the DILA's API), fictitious companies, no network."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from goulot.alerts import service as alert_service
from goulot.api.context import AppContext
from goulot.collect import bodacc
from goulot.collect.sources import SourceError
from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.private import legal, records
from goulot.private import refresh as private_refresh
from goulot.private import service as private_service
from goulot.private.mychain import MyChain
from tests.conftest import db_bytes, setup_vault, unsafe_headers
from tests.private_fixtures import validated_material

NOW = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
TODAY = NOW.date()
CANARY_COMPANY = "Chimie Canari 4N7Q"  # a supplier name that must never leave the vault
SIREN_A = "901908350"  # fictitious, nine digits
SIREN_B = "490100153"


def record(notice_id: str, published: str, nature: str, name: str, city: str, siren: str | None,
           famille: str = "Jugement d'ouverture", detail: str = "", typeavis: str = "annonce") -> dict[str, Any]:
    """A record as the service gives it: `jugement` and `listepersonnes` are JSON inside strings."""
    person: dict[str, Any] = {"typePersonne": "pm", "denomination": name, "formeJuridique": "Société par actions "
                              "simplifiée", "activite": "fabrication de produits chimiques",
                              "adresseSiegeSocial": {"codePostal": "69190", "ville": city}}
    if siren:
        person["numeroImmatriculation"] = {"numeroIdentification": f"{siren[:3]} {siren[3:6]} {siren[6:]}",
                                           "codeRCS": "RCS", "nomGreffeImmat": "Lyon"}
    return {"id": notice_id, "publicationavis": "A", "parution": "20260228", "dateparution": published,
            "numeroannonce": 1, "typeavis": typeavis, "typeavis_lib": "Avis initial", "familleavis": "collective",
            "familleavis_lib": "Procédures collectives", "tribunal": "Greffe du Tribunal de Commerce de Lyon",
            "commercant": name, "ville": city, "registre": [siren, f"{siren[:3]} {siren[3:6]} {siren[6:]}"]
            if siren else None, "cp": "69190", "listepersonnes": json.dumps({"personne": person}),
            "jugement": json.dumps({"type": "initial", "famille": famille, "nature": nature,
                                    "date": published, "complementJugement": detail}),
            "url_complete": f"https://www.bodacc.fr/pages/annonces-commerciales-detail/?q.id=id:{notice_id}"}


class Bulletin:
    """The fictitious service: records by day of publication, answered 100 at a time."""

    def __init__(self, by_day: dict[str, list[dict[str, Any]]]) -> None:
        self.by_day = by_day
        self.seen: list[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        where = request.url.params["where"]
        day = where.split("date'")[1][:10]
        rows = self.by_day.get(day, [])
        offset, limit = int(request.url.params["offset"]), int(request.url.params["limit"])
        return httpx2.Response(200, json={"total_count": len(rows), "results": rows[offset:offset + limit]})

    def client(self) -> httpx2.Client:
        return build_client(Allowlist(set()), transport=httpx2.MockTransport(self.handler))


NOTICES = {
    # the siren-registered supplier is liquidated
    "A2026001": record("A2026001", "2026-11-27", "Jugement d'ouverture de liquidation judiciaire", "SOLVANTS ALPHA SAS",
                       "Lyon 7e Arrondissement", SIREN_A, detail="date de cessation des paiements le 18 Mai 2026"),
    # the supplier known by its name: same name and city, receivership
    "A2026002": record("A2026002", "2026-11-20", "Jugement d'ouverture d'une procédure de redressement judiciaire",
                       f"{CANARY_COMPANY.upper()} SAS", "Saint-Fons", SIREN_B,
                       detail="Jugement prononçant l'ouverture d'une procédure de redressement judiciaire, date de "
                              "cessation des paiements le 2 octobre 2026. Administrateur : SELARL Fictive."),
    # same name, registered office elsewhere: only possible
    "A2026003": record("A2026003", "2026-11-12", "Jugement d'ouverture d'une procédure de sauvegarde",
                       "Transports Gamma", "Paris", "123456782"),
    # same name as the siren-registered site, another company: never matched
    "A2026004": record("A2026004", "2026-10-02", "Jugement d'ouverture de liquidation judiciaire", "Solvants Alpha",
                       "Lyon", "111111118"),
    # cancelled notice: ignored
    "A2026005": record("A2026005", "2026-11-26", "Jugement d'ouverture de liquidation judiciaire",
                       "TRANSPORTS GAMMA", "Paris", "123456782", typeavis="annulation"),
}


def my_doc(siren_b: str = "") -> MyChain:
    return MyChain.model_validate({
        "sites": [
            {"id": "alpha", "name": "Solvants Alpha, Feyzin", "company": "Solvants Alpha", "siren": SIREN_A,
             "city": "Lyon", "country_iso2": "FR", "role": "producer"},
            {"id": "canary", "name": "Usine canari", "company": CANARY_COMPANY, "siren": siren_b,
             "city": "Saint-Fons", "country_iso2": "FR", "role": "processor",
             "alternatives": [{"name": "Repli Fictif GmbH", "status": "qualified", "switch_weeks": 6}]},
            {"id": "gamma", "name": "Transports Gamma", "company": "Transports Gamma", "city": "Lyon",
             "country_iso2": "FR", "role": "distributor"},
            {"id": "abroad", "name": "Usine Delta", "company": "Solvants Alpha", "city": "Anvers",
             "country_iso2": "BE", "role": "producer"},
        ],
        "links": [
            {"source": "alpha", "target": "me", "share_pct": 60, "lead_days": 14},
            {"source": "canary", "target": "me", "share_pct": 30, "lead_days": 21},
            {"source": "gamma", "target": "me", "share_pct": 5},
            {"source": "abroad", "target": "me", "share_pct": 5},
        ],
        "stock_at_user_days": 10,
    })


def saved(ctx: AppContext, doc: MyChain | None = None, vault: bool = True) -> str:
    if vault:
        setup_vault(ctx)
    material_id = validated_material(ctx)
    revision, result = private_service.save(ctx.db, ctx.vault, material_id, doc or my_doc())
    assert revision >= 1, result.errors
    return material_id


def load_bulletin(ctx: AppContext, notices: dict[str, dict[str, Any]] | None = None) -> None:
    with ctx.db.transaction() as conn:
        for r in (notices or NOTICES).values():
            n = bodacc.parse(r, NOW)
            assert n is not None
            bodacc._store(conn, date.fromisoformat(n.published), [n], NOW)


def model(ctx: AppContext, material_id: str) -> Any:
    with ctx.db.connect() as conn:
        found = private_service.model(conn, ctx.vault, material_id)
    assert found is not None
    return found[1]


# --- the public bulletin --------------------------------------------------------------------------------------------
def test_a_notice_is_read_as_the_service_writes_it() -> None:
    n = bodacc.parse(NOTICES["A2026002"], NOW)
    assert n is not None and n.siren == SIREN_B and n.kind == "receivership" and n.city == "Saint-Fons"
    assert n.name_key == "chimie canari 4n7q" and n.judgment_date == "2026-11-20" and "Administrateur" in n.detail
    assert n.url.startswith("https://www.bodacc.fr/") and n.legal_form.startswith("Société par actions")
    assert bodacc.cessation_date(n.detail) == date(2026, 10, 2)
    assert bodacc.cessation_date("date de cessation des paiements le 1er Février 2026") == date(2026, 2, 1)
    assert bodacc.name_key("ARKEMA FRANCE SA") == bodacc.name_key("Arkema") == "arkema"
    assert bodacc.name_key("SAS") == "" and bodacc.name_key("S.A.R.L. de la Gare") == "gare"
    kinds = {
        "Jugement d'ouverture d'une procédure de sauvegarde": "safeguard",
        "Jugement d'ouverture d'une procédure de redressement judiciaire": "receivership",
        "Jugement d'ouverture de liquidation judiciaire simplifiée": "liquidation",
        "Jugement de conversion en liquidation judiciaire de la procédure de redressement judiciaire": "liquidation",
        "Jugement arrêtant le plan de cession": "sale",
        "Jugement arrêtant le plan de redressement": "plan",
        "Jugement prononçant la résolution du plan de redressement": "plan_failed",
        "Jugement de clôture pour insuffisance d'actif": "closed",
        "Dépôt de l'état des créances": "claims",
        "Jugement de plan de redressement": "plan",  # real wordings of 26 and 27 November 2026
        "Jugement arrêtant un plan de cession": "sale",
        "Jugement mettant fin à la procédure de redressement judiciaire": "ended",
        "Jugement d'interdiction de gérer": "other",
        "Autre jugement et ordonnance": "other",
    }
    assert {nature: bodacc.kind_of("", nature) for nature in kinds} == kinds
    # Untrusted text stays text; a record without its own identifier is set aside.
    trap = record("A2026099", "2026-11-27", "Jugement <script>alert(1)</script> d'ouverture de liquidation judiciaire",
                  "X <b>Y</b>", "Lyon", None)
    parsed = bodacc.parse(trap, NOW)
    assert parsed is not None and "<" not in parsed.nature + parsed.name and parsed.siren == ""
    assert bodacc.parse({**trap, "id": "../etc"}, NOW) is None
    # Not kept: a sole trader (a private individual), an incidental decision.
    person = record("A2026098", "2026-11-27", "Jugement d'ouverture de liquidation judiciaire", "DUPONT", "Lyon", None)
    person["listepersonnes"] = json.dumps({"personne": {"typePersonne": "pp", "nom": "DUPONT", "prenom": "Jean"}})
    assert bodacc.parse(person, NOW) is None
    assert bodacc.parse(record("A2026097", "2026-11-27", "Jugement d'interdiction de gérer", "X SAS", "Lyon", None,
                               famille="Autre jugement"), NOW) is None


def test_the_whole_day_is_read_and_nothing_names_a_supplier(ctx: AppContext) -> None:
    day = "2026-11-27"
    many = [record(f"A20269{i:03d}", day, "Jugement d'ouverture de liquidation judiciaire", f"Société {i}", "Lyon",
                   None) for i in range(150)]
    bulletin = Bulletin({day: many})
    assert len(bodacc.fetch_day(bulletin.client(), date(2026, 11, 27), NOW)) == 150
    assert [r.url.params["offset"] for r in bulletin.seen] == ["0", "100"]
    assert {r.url.params["where"] for r in bulletin.seen} == {
        "familleavis=\"collective\" and dateparution=date'2026-11-27'"}  # a day and a family: no company, no city
    # A cycle reads the recent days and a few days of the past year, keeps them, and asks them once.
    bulletin = Bulletin({day: many[:3]})
    saved(ctx)
    assert bodacc.collect(ctx.db, bulletin.client(), NOW) == 3
    asked = {r.url.params["where"].split("date'")[1][:10] for r in bulletin.seen}
    assert {"2026-11-28", "2026-11-27", "2026-11-26", "2026-11-25"} <= asked
    assert len(asked) == bodacc.RECENT_DAYS + bodacc.BACKFILL_PER_CYCLE
    before = len(bulletin.seen)
    bodacc.collect(ctx.db, bulletin.client(), NOW + timedelta(hours=1))
    assert len(bulletin.seen) - before == bodacc.BACKFILL_PER_CYCLE  # recent days are not asked again so soon
    # Nothing of Ma chaîne left in any request.
    assert not any(CANARY_COMPANY.lower() in str(r.url).lower() or SIREN_A in str(r.url) for r in bulletin.seen)


def test_a_silent_or_broken_bulletin_is_an_error(ctx: AppContext) -> None:
    broken = build_client(Allowlist(set()), transport=httpx2.MockTransport(
        lambda r: httpx2.Response(200, json={"error": "no"})))
    with pytest.raises(SourceError):
        bodacc.fetch_day(broken, TODAY, NOW)
    huge = build_client(Allowlist(set()), transport=httpx2.MockTransport(
        lambda r: httpx2.Response(200, json={"total_count": 20000, "results": []})))
    with pytest.raises(SourceError, match="plus que ce que le service laisse lire"):
        bodacc.fetch_day(huge, TODAY, NOW)
    # Old notices leave after a little more than a year.
    old = record("A2025001", "2025-09-01", "Jugement d'ouverture de liquidation judiciaire", "Ancienne", "Lyon", None)
    load_bulletin(ctx, {"old": old})
    recent = record("A2026050", "2026-11-27", "Jugement d'ouverture de liquidation judiciaire", "Récente", "Lyon", None)
    bodacc.collect(ctx.db, Bulletin({"2026-11-27": [recent]}).client(), NOW)
    with ctx.db.connect() as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM legal_notices")] == ["A2026050"]
    with ctx.db.transaction() as conn:  # then a whole week read, Sunday included, all empty
        conn.execute("DELETE FROM legal_days")
        for d in range(1, 8):
            bodacc._store(conn, TODAY - timedelta(days=d), [], NOW)
    with pytest.raises(SourceError, match="source muette"):
        bodacc.collect(ctx.db, Bulletin({}).client(), NOW)


# --- matching on the Mac --------------------------------------------------------------------------------------------
def test_suppliers_are_recognized_by_number_or_by_name_and_city(ctx: AppContext) -> None:
    material_id = saved(ctx)
    load_bulletin(ctx)
    with ctx.db.connect() as conn:
        found = legal.find(conn, model(ctx, material_id).doc, {}, TODAY)
    got = {(m.site.id, m.notice["id"]): m.certainty for m in found}
    assert got == {("alpha", "A2026001"): "certain",  # its SIREN
                   ("canary", "A2026002"): "probable",  # same name, same city, no SIREN on the site
                   ("gamma", "A2026003"): "possible"}  # same name, office in Paris
    # A2026004 has the alpha site's name but another number; A2026005 is a cancellation; the Belgian site is not
    # watched at all, though its company has the same name.
    with ctx.db.connect() as conn:
        assert legal.find(conn, model(ctx, material_id).doc, {"gamma": ["A2026003"]}, TODAY)[-1].site.id != "gamma"


def test_the_latest_judgment_is_the_state_of_a_supplier(ctx: AppContext) -> None:
    material_id = saved(ctx)
    later = record("A2026010", "2026-11-27", "Jugement arrêtant le plan de redressement", f"{CANARY_COMPANY} SAS",
                   "Saint-Fons", SIREN_B, famille="Jugement de plan")
    load_bulletin(ctx, {**NOTICES, "later": later})
    with ctx.db.connect() as conn:
        found = legal.states(legal.find(conn, model(ctx, material_id).doc, {}, TODAY))
    canary = next(s for s in found if s.current.site.id == "canary")
    assert canary.current.notice["kind"] == "plan" and [h.notice["id"] for h in canary.history] == ["A2026002"]


# --- what it implies, in plain words --------------------------------------------------------------------------------
def test_each_notice_is_explained_with_the_users_own_figures(ctx: AppContext) -> None:
    material_id = saved(ctx)
    load_bulletin(ctx)
    with ctx.db.connect() as conn:
        view = legal.overview(conn, ctx.vault, material_id, model(ctx, material_id), "acrylonitrile", None, TODAY)
    by_site = {n["site_id"]: n for n in view["notices"]}
    alpha = by_site["alpha"]
    assert [s["title"] for s in alpha["sections"]] == ["Ce qui s'est passé", "Ce que cela veut dire",
                                                       "Ce que cela change pour toi"]
    happened, meaning, for_you = (s["text"] for s in alpha["sections"])
    assert "Tribunal de Commerce de Lyon" in happened and "SIREN 901 908 350" in happened
    assert "met fin à l'entreprise" in meaning and "les livraisons s'arrêtent" in meaning
    assert "environ 60 % de ton volume d'acrylonitrile" in for_you and "fournisseurs directs" in for_you
    assert "tiendraient environ 1 semaine" in for_you and "aucune alternative qualifiée" in for_you
    actions = " ".join(alpha["actions"])
    assert "Appelle ton interlocuteur chez SOLVANTS ALPHA SAS" in actions
    assert "Lance tout de suite la recherche d'un autre fournisseur" in actions
    assert "résilié de plein droit" in actions
    # Deadlines from the publication (27 November): two months to declare a claim, three to claim back goods.
    assert [(d["date"], d["days_left"]) for d in alpha["deadlines"]] == [("2027-01-27", 60), ("2027-02-27", 91)]
    assert "avant le 27 janvier 2027" in actions and "pas un conseil juridique" in alpha["disclaimer"]
    assert alpha["counts"] and "compte dans ton verdict" in alpha["verdict_note"]
    canary = by_site["canary"]
    assert "cessation des paiements, depuis le 2 octobre 2026" in canary["sections"][1]["text"]
    assert "Plan B déclaré : Repli Fictif GmbH (qualifiée, bascule en 6 semaines)" in canary["sections"][2]["text"]
    assert "N'avance pas d'argent" in " ".join(canary["actions"])
    assert not canary["counts"] and "Dis-moi si c'est bien ton fournisseur" in canary["verdict_note"]
    assert "siège est ailleurs (Paris)" in by_site["gamma"]["verdict_note"]
    assert view["reach"] == {"sites": 3, "with_siren": 1, "others": 1, "days_read": 5,
                             "first_day": "2026-10-02", "last_day": "2026-11-27"}


# --- the personal verdict -------------------------------------------------------------------------------------------
def personal_verdict(ctx: AppContext, material_id: str) -> dict[str, Any]:
    with ctx.db.connect() as conn:
        models = private_service.safe_models(conn, ctx.vault)
    private_refresh.refresh(ctx.db, ctx.vault, NOW, models, verified=True, last_ok_cycle=NOW.isoformat())
    with ctx.db.connect() as conn:
        found = private_refresh.current(conn, ctx.vault, material_id)
    assert found is not None
    return found


def test_only_a_certain_notice_moves_the_personal_verdict(ctx: AppContext) -> None:
    material_id = saved(ctx)
    load_bulletin(ctx, {"probable": NOTICES["A2026002"], "possible": NOTICES["A2026003"]})
    assert personal_verdict(ctx, material_id)["verdict"] == "ras"  # name matches alone change nothing
    load_bulletin(ctx)
    v = personal_verdict(ctx, material_id)
    # 60 % of the volume, a liquidation, 10 days of stock against 14 days of lead time: act now.
    assert v["verdict"] == "ant" and "Annonce légale : liquidation judiciaire de Solvants Alpha, Feyzin" in v[
        "explanation"]
    # A safeguard never calls for « Anticiper stock » alone, whatever the share.
    safe = record("A2026020", "2026-11-27", "Jugement d'ouverture d'une procédure de sauvegarde", "Solvants Alpha",
                  "Lyon", SIREN_A)
    with ctx.db.transaction() as conn:
        conn.execute("DELETE FROM legal_notices")
    load_bulletin(ctx, {"safe": safe})
    assert personal_verdict(ctx, material_id)["verdict"] == "pot"


# --- the alert, and the vault ---------------------------------------------------------------------------------------
def test_announced_once_without_any_private_word(ctx: AppContext) -> None:
    material_id = saved(ctx)
    load_bulletin(ctx)
    with ctx.db.connect() as conn:
        models = private_service.safe_models(conn, ctx.vault)
    with ctx.db.transaction() as conn:
        assert legal.announce(conn, ctx.vault, models, NOW) == 2  # certain and probable; « possible » waits
    with ctx.db.transaction() as conn:
        assert legal.announce(conn, ctx.vault, models, NOW) == 0
    (alert,) = alert_service.legal_alerts(2, NOW)
    for secret in ("acrylonitrile", "Solvants", "SOLVANTS", CANARY_COMPANY, "liquidation", "redressement", SIREN_A):
        assert secret not in alert.text and secret not in alert.dedupe_key
    assert alert.material_id is None and alert_service.legal_alerts(0, NOW) == []
    # The decisions and the announced notices are encrypted: no notice identifier next to a supplier in clear.
    raw = db_bytes(ctx.settings.db_path)
    with ctx.db.connect() as conn:
        (payload,) = conn.execute("SELECT payload FROM private_legal").fetchone()
    assert b"A2026001" not in payload and b"announced" not in payload
    assert CANARY_COMPANY.encode() not in raw
    # The supplier's notices outlive the public bulletin (50 days): kept in the vault, they still explain it later.
    with ctx.db.transaction() as conn:
        conn.execute("DELETE FROM legal_notices")
    with ctx.db.connect() as conn:
        later = legal.for_material(conn, ctx.vault, material_id, models[material_id][1], TODAY + timedelta(days=90))
    assert {s.current.notice["id"] for s in later} == {"A2026001", "A2026002", "A2026003"}
    # Erasing Ma chaîne takes them along.
    assert records.erase_material(ctx.db, ctx.vault, material_id) >= 2
    with ctx.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM private_legal").fetchone()[0] == 0


def test_the_vault_screen_explains_and_takes_the_users_answer(client: TestClient, ctx: AppContext,
                                                               opened: tuple[str, str]) -> None:
    csrf, token = opened
    material_id = saved(ctx, vault=False)
    load_bulletin(ctx)
    base = f"/api/private/materials/{material_id}/legal"
    assert client.get(base).status_code == 403  # no vault token, nothing
    headers = unsafe_headers(csrf, token)
    view = client.get(base, headers=headers).json()
    assert {n["site_id"] for n in view["notices"]} == {"alpha", "canary", "gamma"}
    # « C'est mon fournisseur »: the notice's SIREN goes on the site, a new revision; it now counts.
    r = client.post(f"{base}/A2026002", json={"site_id": "canary", "decision": "mine"}, headers=headers)
    assert r.status_code == 200 and r.json() == {"revision": 2, "siren_set": True}
    canary = next(n for n in client.get(base, headers=headers).json()["notices"] if n["site_id"] == "canary")
    assert canary["certainty"] == "certain" and canary["counts"]
    # « Ce n'est pas lui »: gone for that site.
    r = client.post(f"{base}/A2026003", json={"site_id": "gamma", "decision": "not_mine"}, headers=headers)
    assert r.status_code == 200
    assert "gamma" not in {n["site_id"] for n in client.get(base, headers=headers).json()["notices"]}
    # Unknown notice, unknown site, malformed identifier.
    assert client.post(f"{base}/A2026999", json={"site_id": "gamma", "decision": "mine"},
                       headers=headers).status_code == 404
    assert client.post(f"{base}/A2026001", json={"site_id": "nobody", "decision": "mine"},
                       headers=headers).status_code == 404
    assert client.post(f"{base}/..%2F", json={"site_id": "gamma", "decision": "mine"},
                       headers=headers).status_code in (404, 405)
