"""Legal notices of the suppliers of Ma chaîne (docs/SPEC.md, section 11, « Annonces légales des fournisseurs »).

The bulletin of collective proceedings is public and read in full (`goulot/collect/bodacc.py`); here, on the Mac and
without AI, it is matched with the French sites of Ma chaîne, and each match is explained: what the court decided,
what that kind of proceeding means, what it changes for the user's supply (share of their volume, stock, plan B),
what they can do and before which date. Everything written here names the user's suppliers: it stays in the vault.

- Certain: the notice carries the site's SIREN. It counts in the personal verdict.
- Probable: same name and same city, no SIREN to confirm. Shown, announced, never counted until the user confirms.
- Possible: same name, registered office elsewhere (often a group's head office). Shown only.

A supplier's state is its latest judgment: a plan adopted after a receivership ends the risk; a liquidation after it
replaces it. Not legal advice: the texts say so, and the deadlines they give are the usual ones of French law.
"""

from __future__ import annotations

import calendar
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from goulot.collect.base import fold
from goulot.collect.bodacc import cessation_date, name_key
from goulot.db.connection import utcnow
from goulot.private.mychain import ME, Model, MyChain, Site
from goulot.vault.keys import Vault

LEGAL_FIELD = "private_legal.v1"
WINDOW = timedelta(days=365)
ANNOUNCE_WITHIN = timedelta(days=30)
EFFECT_WITHIN = timedelta(days=365)
WATCHED_ROLES = {"producer", "processor", "distributor", "warehouse"}
# kind: (floor, cap) of s_perso in the personal verdict, for a certain match on the user's paths
EFFECTS = {"liquidation": (3, 3), "plan_failed": (3, 3), "closed": (3, 3), "receivership": (2, 3), "sale": (2, 3),
           "safeguard": (1, 2)}
ANNOUNCED = {"safeguard", "receivership", "liquidation", "sale", "plan_failed", "closed"}
DECISIVE = {"safeguard", "receivership", "liquidation", "sale", "plan", "ended", "plan_failed", "closed"}
LABELS = {"safeguard": "procédure de sauvegarde", "receivership": "redressement judiciaire",
          "liquidation": "liquidation judiciaire", "sale": "plan de cession (reprise)",
          "plan": "plan de continuation adopté", "ended": "fin de la procédure",
          "plan_failed": "plan résolu (non respecté)",
          "closed": "procédure close", "claims": "dépôt de l'état des créances", "other": "décision du tribunal"}
CERTAINTY = {"certain": "même numéro SIREN", "probable": "même nom et même ville", "possible": "même nom, autre ville"}
DISCLAIMER = ("Ce n'est pas un conseil juridique : les délais indiqués sont ceux qu'applique en général le droit "
              "français. Pour un contrat ou une somme importante, vois avec ton juriste ou ton avocat.")


@dataclass
class Match:
    notice: dict[str, Any]
    site: Site
    certainty: str  # certain | probable | possible

    @property
    def supplier(self) -> str:
        """One supplier of one site: by SIREN when the notice has one, else by name."""
        return f"{self.site.id}|{self.notice['siren'] or self.notice['name_key']}"

    @property
    def when(self) -> str:
        return str(self.notice["judgment_date"] or self.notice["published"])


@dataclass
class State:
    """A supplier's latest decisive judgment, and the rest of its notices, newest first."""

    current: Match
    history: list[Match] = field(default_factory=list)


# --- the encrypted row of decisions -------------------------------------------------------------------------------
def _row(conn: sqlite3.Connection, vault: Vault, material_id: str) -> tuple[str, dict[str, Any]] | None:
    for r in conn.execute("SELECT id, payload, key_version FROM private_legal").fetchall():
        data = vault.decrypt_json(LEGAL_FIELD, r["id"], r["key_version"], r["payload"])
        if data.get("material_id") == material_id:
            return r["id"], data
    return None


def decisions(conn: sqlite3.Connection, vault: Vault, material_id: str) -> dict[str, Any]:
    """{"dismissed": {site_id: [notice ids]}, "announced": [notice ids], "kept": {notice id: notice}}. The public
    bulletin stays 50 days in the base; the notices that named a supplier are kept here, encrypted, for a year."""
    row = _row(conn, vault, material_id)
    data = row[1] if row else {}
    return {"dismissed": dict(data.get("dismissed") or {}), "announced": list(data.get("announced") or []),
            "kept": dict(data.get("kept") or {})}


def write_decisions(conn: sqlite3.Connection, vault: Vault, material_id: str, data: dict[str, Any]) -> None:
    row = _row(conn, vault, material_id)
    record_id = row[0] if row else str(uuid.uuid4())
    blob, version = vault.encrypt_json(LEGAL_FIELD, record_id, {"material_id": material_id, **data})
    conn.execute("INSERT INTO private_legal (id, payload, key_version, updated_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, key_version = excluded.key_version, "
                 "updated_at = excluded.updated_at", (record_id, blob, version, utcnow()))


def erase(conn: sqlite3.Connection, vault: Vault, material_id: str) -> int:
    row = _row(conn, vault, material_id)
    return conn.execute("DELETE FROM private_legal WHERE id = ?", (row[0],)).rowcount if row else 0


# --- matching -----------------------------------------------------------------------------------------------------
def _city(text: str) -> tuple[str, ...]:
    """« Lyon 7e Arrondissement », « LYON CEDEX 03 » → (lyon,); « Saint-Fons » → (saint, fons)."""
    words = []
    for w in re.findall(r"[a-z0-9]+", fold(text.split(",")[0])):
        if w.isdigit() or w in {"cedex", "arrondissement", "er", "e", "eme"} or re.fullmatch(r"\d+(e|er|eme)", w):
            break
        words.append(w)
    return tuple(words)


def watched(site: Site) -> bool:
    return site.role in WATCHED_ROLES and (site.country_iso2 in ("FR", "") or bool(site.siren))


def find(conn: sqlite3.Connection, doc: MyChain, dismissed: dict[str, list[str]], today: date,
         kept: dict[str, dict[str, Any]] | None = None) -> list[Match]:
    """Notices of the past year that name a French site of Ma chaîne, newest first: from the public bulletin (two
    indexed lookups per site, its SIREN and the normalized names of its company, name and aliases) and from the
    notices already kept in the vault."""
    since = (today - WINDOW).isoformat()
    remembered = [n for n in (kept or {}).values() if str(n.get("published", "")) >= since]
    out: dict[tuple[str, str], Match] = {}
    for site in doc.sites:
        if not watched(site):
            continue
        skip = set(dismissed.get(site.id, []))
        if site.siren:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM legal_notices WHERE siren = ? AND published >= ? AND notice_type != 'annulation'",
                (site.siren, since))] + [n for n in remembered if n.get("siren") == site.siren]
            for r in rows:
                if r["id"] not in skip:
                    out[(site.id, r["id"])] = Match(r, site, "certain")
        keys = {k for k in (name_key(n) for n in (site.company, site.name, *site.aliases) if n) if k}
        city = _city(site.city)
        for key in sorted(keys):
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM legal_notices WHERE name_key = ? AND published >= ? AND notice_type != 'annulation'",
                (key, since))] + [n for n in remembered if n.get("name_key") == key]
            for r in rows:
                if r["id"] in skip or (site.id, r["id"]) in out:
                    continue
                if site.siren and r["siren"] and r["siren"] != site.siren:
                    continue  # the same name, another company: the site's own number says so
                same_city = bool(city) and _city(r["city"])[:len(city)] == city
                certainty = "probable" if same_city and site.country_iso2 == "FR" else "possible"
                out[(site.id, r["id"])] = Match(r, site, certainty)
    return sorted(out.values(), key=lambda m: (m.when, m.notice["published"], m.notice["id"]), reverse=True)


def states(matches: list[Match]) -> list[State]:
    """One state per supplier: its latest decisive judgment (a claims list or an incidental decision describes the
    proceeding, it does not change its course), with the other notices as history."""
    grouped: dict[str, list[Match]] = {}
    for m in matches:
        grouped.setdefault(m.supplier, []).append(m)
    out = []
    for group in grouped.values():
        decisive = [m for m in group if m.notice["kind"] in DECISIVE] or group
        current = decisive[0]
        out.append(State(current, [m for m in group if m is not current]))
    return sorted(out, key=lambda s: (s.current.when, s.current.notice["id"]), reverse=True)


# --- what counts in the personal verdict ----------------------------------------------------------------------------
def effects(found: list[State], today: date) -> list[dict[str, Any]]:
    """Certain matches whose current judgment threatens supply, as inputs of the personal verdict."""
    out = []
    for st in found:
        m = st.current
        kind = m.notice["kind"]
        if m.certainty != "certain" or kind not in EFFECTS:
            continue
        if kind == "closed" and "extinction" in fold(m.notice["nature"]):
            continue  # closed because every debt was paid: good news
        if date.fromisoformat(m.when) + EFFECT_WITHIN < today:
            continue
        floor, cap = EFFECTS[kind]
        out.append({"id": f"legal:{m.notice['id']}", "site_id": m.site.id, "kind": kind, "date": m.when,
                    "floor": floor, "cap": cap, "label": LABELS[kind], "name": m.notice["name"]})
    return out


def for_material(conn: sqlite3.Connection, vault: Vault, material_id: str, model: Model | None, today: date
                 ) -> list[State]:
    if model is None:
        return []
    data = decisions(conn, vault, material_id)
    return states(find(conn, model.doc, data["dismissed"], today, data["kept"]))


KEPT_FIELDS = ("id", "published", "kind", "notice_type", "nature", "judgment_date", "detail", "siren", "name",
               "name_key", "legal_form", "activity", "city", "postcode", "tribunal", "url")


def announce(conn: sqlite3.Connection, vault: Vault, models: dict[str, tuple[int, Model]], now: datetime) -> int:
    """At each cycle: the notices that name a supplier are kept in the vault (the public bulletin leaves the base
    after 50 days); the recent serious ones, certain or probable, not yet announced, are marked and counted. The
    alert itself says nothing more than that there is one."""
    count = 0
    today = now.date()
    for material_id, (_, model) in models.items():
        data = decisions(conn, vault, material_id)
        seen = set(data["announced"])
        found = find(conn, model.doc, data["dismissed"], today, data["kept"])
        kept = {k: v for k, v in data["kept"].items() if str(v.get("published", "")) >= (today - WINDOW).isoformat()}
        kept.update({m.notice["id"]: {f: m.notice.get(f) for f in KEPT_FIELDS} for m in found})
        fresh = []
        for st in states(found):
            m = st.current
            if (m.certainty in ("certain", "probable") and m.notice["kind"] in ANNOUNCED
                    and m.notice["id"] not in seen
                    and date.fromisoformat(m.notice["published"]) + ANNOUNCE_WITHIN >= today):
                fresh.append(m.notice["id"])
        if fresh or kept != data["kept"]:
            data["announced"] = sorted(seen | set(fresh))
            data["kept"] = kept
            write_decisions(conn, vault, material_id, data)
            count += len(fresh)
    return count


# --- explanations ---------------------------------------------------------------------------------------------------
def add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _fr(day: date) -> str:
    months = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
              "novembre", "décembre")
    return f"{day.day}{'er' if day.day == 1 else ''} {months[day.month - 1]} {day.year}"


def _weeks(days: float) -> str:
    w = days / 7
    return f"{w:.0f} semaine{'s' if w >= 1.5 else ''}" if w >= 1 else f"{days:.0f} jour{'s' if days >= 2 else ''}"


def _meaning(n: dict[str, Any]) -> str:
    kind, nature, detail = n["kind"], fold(n["nature"]), fold(n["detail"])
    stop = cessation_date(n["detail"])
    since = f", depuis le {_fr(stop)} selon le tribunal" if stop else ""
    if kind == "safeguard":
        return ("La sauvegarde est demandée par l'entreprise elle-même, avant d'être en défaut de paiement. Elle "
                "continue de fonctionner normalement, avec ses équipes et ses dirigeants ; ses dettes antérieures "
                "sont gelées le temps de bâtir un plan, pendant une période d'observation de 6 mois, renouvelable, "
                "18 mois au plus. C'est le signe d'une difficulté sérieuse, pas d'un arrêt.")
    if kind == "receivership":
        return ("Le redressement judiciaire est ouvert quand l'entreprise ne peut plus payer ses dettes exigibles "
                f"avec ce qu'elle a en caisse (cessation des paiements{since}). Elle continue de produire pendant une "
                "période d'observation de 6 mois, renouvelable, 18 mois au plus, sous le contrôle de personnes "
                "nommées par le tribunal. À la fin, trois issues : un plan si elle peut repartir, la reprise par un "
                "repreneur, ou la liquidation.")
    if kind == "liquidation":
        text = ("La liquidation judiciaire met fin à l'entreprise : le tribunal juge son redressement impossible. Un "
                "liquidateur vend ses biens pour payer les créanciers, et les livraisons s'arrêtent.")
        if "conversion" in nature:
            text += " Elle suit un redressement qui n'a pas abouti."
        if "maintien" in detail or "poursuite de l'activite" in detail:
            text += (" L'annonce mentionne une poursuite provisoire de l'activité : quelques semaines ou quelques "
                     "mois, le temps de trouver un repreneur, pas davantage.")
        return text
    if kind == "sale":
        return ("Le tribunal a choisi un repreneur pour tout ou partie de l'activité. Les usines, le personnel et "
                "certains contrats passent au repreneur ; l'ancienne société, elle, sera liquidée. Ton contrat n'est "
                "transféré que si le tribunal l'a inclus dans la reprise.")
    if kind == "plan":
        return ("Le tribunal a adopté un plan : l'entreprise continue, avec ses dettes étalées sur plusieurs années, "
                "10 ans au plus. La procédure s'achève : c'est une bonne nouvelle. Le plan peut toutefois échouer "
                "s'il n'est pas tenu, et ramener le tribunal à la liquidation.")
    if kind == "ended":
        return ("Le tribunal a mis fin à la procédure : l'entreprise a retrouvé de quoi payer ses dettes, ou n'a plus "
                "besoin de la protection du tribunal. Le risque retombe.")
    if kind == "plan_failed":
        return ("Le plan qui devait sauver l'entreprise n'a pas été tenu, et le tribunal l'a résolu. En général, "
                "cela ouvre une liquidation ou un nouveau redressement.")
    if kind == "closed":
        if "extinction" in nature:
            return "La procédure est close parce que toutes les dettes ont été payées : l'affaire est réglée."
        return ("La procédure est close faute d'argent pour payer les dettes (insuffisance d'actif) : la société a "
                "cessé son activité et n'a plus rien à distribuer.")
    if kind == "claims":
        return ("Le mandataire a déposé au greffe l'état des créances, la liste des dettes qu'il reconnaît. Une "
                "contestation n'est possible que pendant un délai court qui court à partir de cette publication.")
    return f"Le tribunal a rendu une décision dans une procédure déjà ouverte : « {n['nature']} »."


def _for_you(m: Match, model: Model, material: str, coverage: dict[str, Any] | None) -> tuple[str, list[str]]:
    """What it changes for the user's supply, from their own figures; and the facts the actions rely on."""
    site = m.site
    share = model.exposure.get(site.id, 0.0)
    facts: list[str] = []
    if share <= 0:
        return (f"Ton site « {site.name} » n'est sur aucun de tes chemins d'approvisionnement déclarés : rien ne "
                "change pour ton stock. Si tu travailles encore avec lui, ajoute son lien dans Ma chaîne."), facts
    of = f"d'{material}" if fold(material[:1]) in "aeiouyh" and material else f"de {material}"
    parts = [f"« {site.name} » assure environ {100 * share:.0f} % de ton volume {of}"]
    sole = model.direct_suppliers() == [site.id]
    if sole:
        parts.append("c'est ton seul fournisseur direct")
    elif site.id in model.direct_suppliers():
        parts.append("c'est un de tes fournisseurs directs")
    else:
        parts.append("en amont de tes fournisseurs directs")
    text = " ; ".join(parts) + "."
    delay = model.private_delay(site.id)
    stock_user = model.doc.stock_at_user_days
    if stock_user is None and coverage and coverage.get("stock_weeks") is not None:
        stock_user = 7 * float(coverage["stock_weeks"])
    buffer = (delay["days"] if delay else 0.0) + (stock_user or 0.0) + (model.doc.stock_in_transit_days or 0.0)
    if buffer > 0:
        text += f" Si ses livraisons s'arrêtaient aujourd'hui, ton stock et ceux de la chaîne tiendraient environ " \
                f"{_weeks(buffer)}."
        facts.append(f"tes stocks tiennent environ {_weeks(buffer)}")
    else:
        text += " Tu n'as déclaré aucun stock : un arrêt de ses livraisons se sentirait tout de suite."
        facts.append("aucun stock déclaré")
    lead = delay["lead_days"] if delay else None
    if lead:
        text += f" Ton délai de commande sur ce chemin est de {_weeks(lead)}."
    alts = model.plan_b([site.id])
    if alts:
        best = alts[0]
        weeks = f", bascule en {best['switch_weeks']:g} semaines" if best.get("switch_weeks") is not None else ""
        text += f" Plan B déclaré : {best['name']} ({best['status']}{weeks})."
        facts.append(f"plan B : {best['name']}")
    elif share >= 0.10 or sole:
        text += " Tu n'as déclaré aucune alternative qualifiée pour ce volume."
        facts.append("aucune alternative qualifiée")
    return text, facts


def _actions(m: Match, opening: bool, deadlines: list[dict[str, Any]], facts: list[str]) -> list[str]:
    kind = m.notice["kind"]
    name = m.notice["name"] or m.site.name
    out: list[str] = []
    if kind in ("safeguard", "receivership", "liquidation", "sale", "plan_failed"):
        out.append(f"Appelle ton interlocuteur chez {name} : demande si les livraisons continuent, à quelles "
                   "conditions, et qui décide désormais pour l'entreprise.")
    if kind in ("liquidation", "plan_failed", "closed") and "aucune alternative qualifiée" in facts:
        out.append("Lance tout de suite la recherche d'un autre fournisseur : sans alternative qualifiée, c'est le "
                   "délai de qualification qui fixe ta marge.")
    elif kind in ("liquidation", "plan_failed"):
        out.append("Commande ailleurs ce qui ne peut pas attendre, et prépare la bascule vers ton plan B.")
    if kind in ("receivership", "safeguard"):
        out.append("N'avance pas d'argent : pas de nouvel acompte, préfère le paiement à la livraison.")
        out.append("Garde un œil sur la suite : l'annonce de la fin de la période d'observation dira s'il repart, "
                   "s'il est repris ou s'il est liquidé. Goulot te la signalera.")
    if kind == "sale":
        out.append("Demande qui est le repreneur et si ton contrat fait partie de la reprise. Un nouveau "
                   "propriétaire peut changer les prix, les quantités ou le procédé : prévois de requalifier le "
                   "produit si le site ou la recette change.")
    if opening and kind in ("safeguard", "receivership", "liquidation"):
        out.append("Commandes en cours et contrat cadre : ils ne s'arrêtent pas du seul fait de la procédure. Celui "
                   "que le tribunal a nommé (administrateur ou liquidateur) décide de les poursuivre ou non ; tu peux "
                   "le lui demander par écrit, et sans réponse dans le mois, le contrat est résilié de plein droit.")
    for d in deadlines:
        out.append(f"{d['what']} : avant le {_fr(date.fromisoformat(d['date']))}.")
    if kind in ("plan", "ended"):
        out.append("Rien d'urgent. Le risque baisse, mais garde ton plan B à jour tant que le plan n'a pas fait ses "
                   "preuves.")
    if kind == "closed" and "extinction" not in fold(m.notice["nature"]):
        out.append("Une fois ce fournisseur remplacé, retire-le de Ma chaîne ou marque-le comme fermé.")
    if kind == "claims":
        out.append("Si tu as déclaré une créance, vérifie au greffe qu'elle figure dans l'état, et conteste vite si "
                   "elle manque.")
    return out


def _deadlines(m: Match, opening: bool, today: date) -> list[dict[str, Any]]:
    """The two dates a French judgment opening a proceeding sets for its counterparties, from its publication."""
    if not opening or m.notice["kind"] not in ("safeguard", "receivership", "liquidation"):
        return []
    published = date.fromisoformat(m.notice["published"])
    out = []
    for what, months in (("Déclarer ta créance au mandataire, si ce fournisseur te doit de l'argent (acompte, avoir, "
                          "marchandise payée et non livrée) ; 2 mois de plus si ton entreprise est établie hors de "
                          "France", 2),
                         ("Revendiquer ce qui t'appartient chez lui (outillage, moules, emballages consignés, "
                          "marchandise vendue avec réserve de propriété)", 3)):
        due = add_months(published, months)
        out.append({"what": what, "date": due.isoformat(), "days_left": (due - today).days})
    return out


def explain(st: State, model: Model, material: str, coverage: dict[str, Any] | None, today: date) -> dict[str, Any]:
    m = st.current
    n = m.notice
    kind = n["kind"]
    opening = "ouverture" in fold(n["nature"])
    judged = date.fromisoformat(m.when)
    name = n["name"] or m.site.name
    city = f" ({n['city']})" if n["city"] else ""
    court = n["tribunal"].replace("Greffe du ", "le ") if n["tribunal"] else "le tribunal"
    happened = f"Le {_fr(judged)}, {court} a rendu ce jugement pour {name}{city}"
    happened += f", SIREN {n['siren'][:3]} {n['siren'][3:6]} {n['siren'][6:]}" if n["siren"] else ""
    happened += f" : « {n['nature']} ». L'annonce a paru au Bulletin officiel le " \
                f"{_fr(date.fromisoformat(n['published']))}."
    for_you, facts = _for_you(m, model, material, coverage)
    deadlines = _deadlines(m, opening, today)
    counts = any(e["id"] == f"legal:{n['id']}" for e in effects([st], today))
    if m.certainty == "certain":
        note = ("Elle compte dans ton verdict personnel : l'annonce porte le numéro SIREN de ton site." if counts else
                "L'annonce porte le numéro SIREN de ton site. Ce jugement ne menace pas tes livraisons : il ne "
                "change pas ton verdict.")
    elif m.certainty == "probable":
        note = ("Même nom et même ville que ton site, mais tu n'as pas renseigné son numéro SIREN : elle ne compte pas "
                "encore dans ton verdict. Dis-moi si c'est bien ton fournisseur.")
    else:
        note = (f"Même nom que ton site, mais le siège est ailleurs{city} : c'est peut-être une autre société, ou le "
                "siège de ton fournisseur. Vérifie le numéro SIREN avant d'en tenir compte.")
    return {
        "id": n["id"], "site_id": m.site.id, "site": m.site.name, "certainty": m.certainty,
        "how": CERTAINTY[m.certainty], "kind": kind, "kind_label": LABELS[kind],
        "headline": f"{LABELS[kind][:1].upper()}{LABELS[kind][1:]} : {name}",
        "published": n["published"], "judgment_date": n["judgment_date"], "name": name, "siren": n["siren"],
        "city": n["city"], "tribunal": n["tribunal"], "nature": n["nature"], "detail": n["detail"], "url": n["url"],
        "sections": [{"title": "Ce qui s'est passé", "text": happened},
                     {"title": "Ce que cela veut dire", "text": _meaning(n)},
                     {"title": "Ce que cela change pour toi", "text": for_you}],
        "actions": _actions(m, opening, [d for d in deadlines if d["days_left"] >= 0], facts),
        "deadlines": deadlines, "verdict_note": note, "counts": counts,
        "history": [{"id": h.notice["id"], "date": h.when, "label": LABELS[h.notice["kind"]],
                     "nature": h.notice["nature"], "url": h.notice["url"]} for h in st.history],
        "disclaimer": DISCLAIMER,
    }


def overview(conn: sqlite3.Connection, vault: Vault, material_id: str, model: Model | None, material: str,
             coverage: dict[str, Any] | None, today: date) -> dict[str, Any]:
    """What the vault screen shows: the explained notices, and how far the watch reaches (sites covered, with a
    SIREN, days of the bulletin read)."""
    sites = [s for s in model.doc.sites if watched(s)] if model is not None else []
    days = conn.execute("SELECT COUNT(*), MIN(day), MAX(day) FROM legal_days").fetchone()
    found = for_material(conn, vault, material_id, model, today)
    return {
        "notices": [explain(st, model, material, coverage, today) for st in found] if model is not None else [],
        "reach": {"sites": len(sites), "with_siren": sum(1 for s in sites if s.siren),
                  "others": (len(model.doc.sites) - len(sites)) if model is not None else 0,
                  "days_read": int(days[0] or 0), "first_day": days[1], "last_day": days[2]},
    }


def dismiss(conn: sqlite3.Connection, vault: Vault, material_id: str, site_id: str, notice_id: str) -> None:
    data = decisions(conn, vault, material_id)
    data["dismissed"].setdefault(site_id, [])
    if notice_id not in data["dismissed"][site_id]:
        data["dismissed"][site_id].append(notice_id)
    write_decisions(conn, vault, material_id, data)


def confirmed_doc(doc: MyChain, site_id: str, siren: str) -> MyChain | None:
    """Ma chaîne with the SIREN of the notice set on the site the user confirmed; None when nothing changes."""
    if not re.fullmatch(r"\d{9}", siren) or site_id == ME:
        return None
    sites = []
    changed = False
    for s in doc.sites:
        if s.id == site_id and s.siren != siren:
            sites.append(s.model_copy(update={"siren": siren}))
            changed = True
        else:
            sites.append(s)
    return doc.model_copy(update={"sites": sites}) if changed else None
