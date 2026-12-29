"""Routes of « Marchés », « Fiche matière » and « Fiabilité » (phase 3). Public data only: Ma chaîne, signals and
the personal verdict are under /api/private/; a closed vault shows only the label of the personal verdict and its
action window (`locked_summary`). Events found only through Ma chaîne never appear here (`public_events`). Model
texts are returned as strings, displayed as text and clipped by the page."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from goulot.api.context import AppContext
from goulot.api.private_routes import locked_summary
from goulot.chain import mapdata, store
from goulot.collect.runner import freshness, material_watch
from goulot.db.connection import set_setting
from goulot.ledger import chain, outcomes, replay, report
from goulot.llm.budget import BudgetExceeded, raise_headroom, watch_mode
from goulot.pipeline import analysis, analyst
from goulot.pipeline.grouping import KAUB_CRITICAL_CM
from goulot.pipeline.verdict import LABELS, PRESSURE_LABELS, describe
from goulot.pipeline.visibility import serious_event, set_aside
from goulot.prices import margin
from goulot.prices import store as prices
from goulot.security.secrets import get_secret

UUID_RE = re.compile(r"^[0-9a-f-]{36}$")
INSTRUMENT_RE = re.compile(r"^[a-z_]+:[A-Za-z0-9_.=^|&\-]{1,80}$")
CODE_RE = re.compile(r"^[A-Za-z0-9_.=^|&\-]{1,80}$")
USER_SOURCES = {"fred": 1, "bls_ppi": 4, "eurostat": 4, "yahoo_chart": 6, "stooq": 6}
ROLE_RANK = {"direct": None, "official": 2, "index": 4, "input": None}
STATUS = {"confirmed_ongoing": ("En cours", "ongoing"), "preparing": ("En préparation", "preparing"),
          "early": ("Signal précoce", "early"), "ended": ("Terminé", "ended")}


class RaiseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    extra_usd: float = Field(gt=0, le=15)


class ToggleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class LinkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(pattern=r"^(fred|bls_ppi|eurostat|yahoo_chart|stooq)$")
    code: str = Field(pattern=CODE_RE.pattern)
    role: str = Field(pattern=r"^(direct|official|index|input)$")
    name: str = Field(min_length=1, max_length=120)
    node_key: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,80}$")


def _status(e: dict[str, Any]) -> tuple[str, str]:
    if e["event_status"] == "resolved":
        return STATUS["ended"]
    if e["confirmation"] != "confirmed":
        return STATUS["early"]
    if e["event_status"] in ("threatened", "announced"):
        return STATUS["preparing"]
    return STATUS["confirmed_ongoing"]


def _verdict(conn: Any, material_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM verdicts WHERE material_id = ? AND scope = 'market' AND current = 1",
                       (material_id,)).fetchone()
    if row is None:
        return None
    v = {k: row[k] for k in ("verdict", "pressure", "x_weeks", "x_low", "x_high", "window_weeks", "window_assumed",
                             "rules_only", "break_in", "explanation", "created_at")}
    v["label"] = (f"Problème potentiel à {row['x_weeks']:.0f} sem." if row["verdict"] == "pot" and row["x_weeks"]
                  else LABELS[row["verdict"]])
    v["pressure_label"] = PRESSURE_LABELS[row["pressure"]]
    v["event_ids"] = json.loads(row["event_ids"])
    v["explanation"] = describe(row["verdict"], row["pressure"], len(v["event_ids"]), row["x_low"], row["x_high"],
                                row["window_weeks"], row["x_weeks"], bool(row["window_assumed"]),
                                bool(row["rules_only"]))
    return v


def _tightening(result: dict[str, Any]) -> dict[str, Any]:
    """The most severe tightening impact of an analysis, {} when it finds none."""
    impacts = [c for c in result.get("commodity_impacts", []) if c.get("net_balance_effect") == "tightening"]
    return max(impacts, key=lambda c: int(c.get("severity", 0)), default={})


def _situation(conn: Any, events: list[dict[str, Any]], event_ids: list[str]) -> list[dict[str, Any]]:
    """What is behind the verdict, event by event: the analysis already paid for (no new AI call), or the triage's
    summary when there is none yet, and the sources read. Texts from sources and models, displayed as text."""
    out = []
    for e in events:
        if e["id"] not in event_ids:
            continue
        result = analysis.latest_valid(conn, e["id"]) or {}
        row = conn.execute("SELECT summary FROM events WHERE id = ?", (e["id"],)).fetchone()
        main = _tightening(result)
        duration = main.get("expected_duration_days") or {}
        confidence = result.get("confidence") or {}
        out.append({
            "id": e["id"], "letter": e["letter"], "title": e["title"], "place": e["place"],
            "status_label": e["status_label"], "lineages": e["lineages"], "nodes": e["nodes"],
            "headline": result.get("headline", ""), "summary": result.get("summary") or row["summary"] or "",
            "analysed": bool(result), "severity": main.get("severity"),
            "duration_low": duration.get("low"), "duration_high": duration.get("high"),
            "transmission": main.get("transmission_chain", []), "buffers": main.get("buffers", []),
            "uncertainties": confidence.get("main_uncertainties", []),
            "confidence": confidence.get("analysis_confidence"), "triggers": result.get("monitoring_triggers", []),
            "sources": [dict(r) for r in conn.execute(
                "SELECT a.title, a.url, a.published_at, ea.reliability, "
                "COALESCE(NULLIF(a.provider_domain, ''), a.domain) AS publisher FROM event_articles ea "
                "JOIN articles a ON a.id = ea.article_id WHERE ea.event_id = ? "
                "ORDER BY ea.reliability DESC, a.published_at DESC LIMIT 6", (e["id"],))],
        })
    return out


def _series_payload(s: Any, months: int) -> dict[str, Any] | None:
    if s is None:
        return None
    start = s.points[-1][0] - timedelta(days=30 * months)
    points = [{"day": d.isoformat(), "value": v} for d, v in s.points if d >= start]
    first = points[0]["value"] if points else None
    last = points[-1]["value"] if points else None
    return {"name": s.name, "rank": s.rank, "frequency": s.frequency, "source": s.source, "unit": s.unit,
            "points": points,
            "change_pct": round(100 * (last / first - 1), 2) if first and last else None}


def _hazard_details(conn: Any, event_id: str) -> dict[str, Any]:
    """The structured fields of the hazard item behind an event (GDACS event type), for the size of its zone."""
    row = conn.execute("SELECT a.details FROM event_articles ea JOIN articles a ON a.id = ea.article_id "
                       "WHERE ea.event_id = ? ORDER BY a.id LIMIT 1", (event_id,)).fetchone()
    return json.loads(row[0]) if row else {}


def _link_state(conn: Any, instrument_id: str) -> dict[str, Any]:
    """What a price series holds, and why it is empty when it is: its first and last points, its unit, the customs
    codes it was computed on (text of the code's own closed list, never of the source)."""
    row = conn.execute("SELECT unit, currency, params, last_point_at, last_status FROM instruments WHERE id = ?",
                       (instrument_id,)).fetchone()
    first = conn.execute("SELECT MIN(day), COUNT(*) FROM prices WHERE instrument_id = ?", (instrument_id,)).fetchone()
    params = json.loads(row["params"] or "{}") if row else {}
    return {"first_point": first[0], "points": int(first[1] or 0), "last_point": row["last_point_at"] if row else None,
            "unit": prices.unit_with_currency(row["unit"], row["currency"]) if row else "",
            "status": row["last_status"] if row else "",
            "computed_on": [str(x)[:120] for x in params.get("hs10_labels", [])][:6]}


def link_reason(e: dict[str, Any], links: list[str], nodes: dict[str, dict[str, Any]], details: dict[str, Any]) -> str:
    """Why the event concerns the material, in a few words, computed from its links (never from the model)."""
    from goulot.chain.leadtimes import great_circle_km

    linked = [nodes[k] for k in links if k in nodes]
    upstream = [n for n in linked if n["tier"] > 0]
    names = ", ".join(n["name"] for n in upstream[:2])
    if e["origin"] == "logistics" and details.get("station"):
        river, station = str(details.get("waterway", "fleuve")).split(" (")[0], str(details["station"]).title()
        level = details.get("level_cm")
        if isinstance(level, int | float) and level < KAUB_CRITICAL_CM:
            return f"{river} au niveau critique à {station} : péniches très limitées sur tout le fleuve"
        return f"niveau du {river} à {station}, passage des péniches vers les sites en amont"
    if e["origin"] in ("hazard", "logistics"):
        passages = [n["name"] for n in upstream if n["node_type"] in ("chokepoint", "waterway")]
        if passages:
            return f"passage obligé de la chaîne : {', '.join(passages[:2])}"
        located = [n for n in upstream if n["lat"] is not None and n["lon"] is not None]
        if e["lat"] is not None and e["lon"] is not None and located:
            dist, site = min((great_circle_km(e["lat"], e["lon"], n["lat"], n["lon"]), n["name"]) for n in located)
            return f"sur le site de {site}" if dist < 1 else f"à {dist:.0f} km de {site}"
        return f"zone de {names}" if names else "zone de la chaîne"
    if e["origin"] == "policy":
        return f"mesure qui vise {names}" if names else "mesure qui vise la matière"
    link = details.get("link")  # how the triage (v2) says the fact touches the chain; absent on older events
    if link == "site" and names:
        return f"fait qui touche {names}"
    if link == "route" and names:
        return f"passage de la chaîne : {names}"
    if link == "country" and names:
        return f"fait à l'échelle du pays producteur : {names}"
    if link == "material":
        return "fait qui vise la matière elle-même"
    return f"l'article cite {names}" if names else "l'article cite la matière"


def _press_link(conn: Any, event_id: str) -> dict[str, Any]:
    """The most precise link given by the triage of the event's articles."""
    found = {json.loads(r[0]).get("link") for r in conn.execute(
        "SELECT t.result FROM event_articles ea JOIN triage t ON t.article_id = ea.article_id AND t.state = 'done' "
        "JOIN events e ON e.id = ea.event_id AND e.material_id = t.material_id WHERE ea.event_id = ?", (event_id,))}
    return {"link": next((k for k in ("site", "route", "country", "material") if k in found), None)}


def _events(conn: Any, material_id: str, nodes: dict[str, dict[str, Any]], today: datetime) -> list[dict[str, Any]]:
    """Events of the last 60 days, lettered in order; an event without a place sits on its first located node."""
    events = []
    rows = conn.execute("SELECT * FROM public_events WHERE material_id = ? AND last_seen_at >= ? "
                        "ORDER BY first_seen_at", (material_id,
                                                   (today - timedelta(days=60)).isoformat())).fetchall()
    rows = [e for e in rows if not set_aside(conn, e["id"])]
    for i, e in enumerate(rows):
        label, kind = _status(dict(e))
        links = [r[0] for r in conn.execute("SELECT node_key FROM event_links WHERE event_id = ?", (e["id"],))]
        result = analysis.latest_valid(conn, e["id"])
        severity = int(_tightening(result).get("severity", 0) if result else e["severity_hint"])
        hyp = next((h for h in (result or {}).get("hypotheses", []) if h["horizon"] == "20d"
                    and h["metric"] == "outright_price"), None)
        publishers = [r[0] for r in conn.execute(
            "SELECT DISTINCT COALESCE(NULLIF(a.provider_domain, ''), a.domain) FROM event_articles ea "
            "JOIN articles a ON a.id = ea.article_id WHERE ea.event_id = ? LIMIT 5", (e["id"],))]
        details = (_hazard_details(conn, e["id"]) if e["origin"] in ("hazard", "logistics")
                   else _press_link(conn, e["id"]))
        lat, lon = e["lat"], e["lon"]
        if lat is None:
            located = [nodes[k] for k in links if k in nodes and nodes[k]["lat"] is not None]
            lat, lon = (located[0]["lat"], located[0]["lon"]) if located else (None, None)
        events.append({
            "id": e["id"], "letter": chr(ord("A") + i % 26), "title": e["title"], "place": e["place"],
            "status_label": label, "status": kind, "c_fait": e["c_fait"], "lineages": e["lineages"],
            "nodes": [nodes[k]["name"] for k in links if k in nodes], "node_keys": [k for k in links if k in nodes],
            "publishers": publishers,
            "first_seen": e["first_seen_at"], "lat": lat, "lon": lon,
            "analysis_state": e["analysis_state"],
            "impact": {"p10": hyp["move_p10"], "p90": hyp["move_p90"], "probability": hyp["probability"],
                       "unit": hyp["move_unit"]} if hyp else None,
            "headline": (result or {}).get("headline", ""),
            "future_dates": json.loads(e["future_dates"]),
            "event_type": e["event_type"], "origin": e["origin"], "country_iso2": e["country_iso2"],
            "details": details if e["origin"] == "hazard" else {},
            "why": link_reason(dict(e), links, nodes, details),
            "confirmation": e["confirmation"], "severity_hint": e["severity_hint"],
            "level": mapdata.event_level(kind, severity),
        })
    return events


def build_router(ctx: AppContext) -> APIRouter:
    router = APIRouter(prefix="/api")

    def now() -> datetime:
        return datetime.fromtimestamp(ctx.clock.time(), UTC)

    def material_or_404(conn: Any, material_id: str) -> dict[str, Any]:
        if not UUID_RE.match(material_id):
            raise HTTPException(404, "Introuvable.")
        m = store.get_material(conn, material_id)
        if m is None:
            raise HTTPException(404, "Matière introuvable.")
        return m

    @router.get("/markets")
    def markets() -> dict[str, Any]:
        at = now()
        fresh = freshness(ctx.db, at)
        out = []
        with ctx.db.connect() as conn:
            for m in store.list_materials(conn):
                best = prices.best_series(conn, m["id"]) if m["status"] == "validated" else None
                series = _series_payload(best, 2)
                out.append({**m, "verdict": _verdict(conn, m["id"]), "personal": locked_summary(ctx, m["id"]),
                            "watch": material_watch(conn, m, at),
                            "series": {**series, "points": series["points"][-40:]} if series else None})
            archived = [{**m, "open_advice": outcomes.open_advice(conn, m["id"])} for m in store.list_archived(conn)]
        return {"freshness": fresh, "materials": out, "archived": archived}

    @router.get("/materials/{material_id}/sheet")
    def sheet(material_id: str) -> dict[str, Any]:
        today = now()
        with ctx.db.connect() as conn:
            m = material_or_404(conn, material_id)
            nodes = {n["node_key"]: n for n in store.load_chain(conn, material_id)["nodes"]}
            events = _events(conn, material_id, nodes, today)
            best = prices.best_series(conn, material_id)
            margin_series = margin.for_material(conn, material_id)
            margin_trend = margin.trend(margin_series)
            series_links = [{"instrument_id": r["instrument_id"], "name": r["name"], "role": r["role"],
                             "rank": r["rank"], "validated": bool(r["validated"]), "proposed_by": r["proposed_by"],
                             **_link_state(conn, r["instrument_id"])}
                            for r in prices.links(conn, material_id)]
            upcoming = [{"date": d["date"], "what": d["what"], "source": "chaîne"}
                        for d in store.load_chain(conn, material_id)["dates"]]
            upcoming += [{"date": d["date"], "what": d["what"], "source": e["letter"]} for e in events
                         for d in e["future_dates"]]
            this_month = today.date().isoformat()[:7]
            upcoming = sorted([u for u in upcoming if u["date"] >= this_month], key=lambda u: u["date"])[:12]
            sites = [{"name": n["name"], "lat": n["lat"], "lon": n["lon"], "type": n["node_type"]}
                     for n in nodes.values() if n["lat"] is not None]
            verdict = _verdict(conn, material_id)
            situation = _situation(conn, events, verdict["event_ids"]) if verdict else []
            reading = analyst.latest(conn, material_id)
        return {
            "material": m, "verdict": verdict, "personal": locked_summary(ctx, material_id), "situation": situation,
            "analyst": reading, "freshness": freshness(ctx.db, today), "events": events,
            "series": _series_payload(best, 12), "links": series_links, "upcoming": upcoming, "sites": sites,
            "margin": {"trend": margin_trend[0], "change_pct_20": margin_trend[1],
                       "series": _series_payload(margin_series, 6)} if margin_trend else None,
        }

    @router.get("/hotspots")
    def world_hotspots() -> dict[str, Any]:
        with ctx.db.connect() as conn:
            return {"hotspots": mapdata.world_hotspots(conn)}

    @router.get("/materials/{material_id}/map")
    def material_map(material_id: str) -> dict[str, Any]:
        with ctx.db.connect() as conn:
            material_or_404(conn, material_id)
            data = mapdata.build(conn, material_id)
            nodes = {n["node_key"]: n for n in store.load_chain(conn, material_id)["nodes"]}
            events = _events(conn, material_id, nodes, now())
            data["zones"] = mapdata.zones(conn, material_id, events)
        data["events"] = [{k: e[k] for k in ("id", "letter", "title", "place", "status", "status_label", "lat",
                                              "lon", "nodes", "node_keys", "level")} for e in events]
        return mapdata.mark_exposure(data)

    @router.post("/materials/{material_id}/links")
    def add_link(material_id: str, body: LinkBody) -> dict[str, str]:
        with ctx.db.transaction() as conn:
            material_or_404(conn, material_id)
            rank = ROLE_RANK.get(body.role) or USER_SOURCES[body.source]
            if body.source in ("yahoo_chart", "stooq"):
                rank = 6  # fallback only
            frequency = "monthly" if body.source in ("bls_ppi", "eurostat") else "daily"
            iid = prices.ensure_instrument(conn, body.source, body.code, body.name, rank=rank, frequency=frequency)
            prices.link(conn, material_id, iid, body.role, proposed_by="user", validated=True, node_key=body.node_key)
        return {"instrument_id": iid}

    @router.post("/materials/{material_id}/links/{instrument_id}/validate")
    def validate_link(material_id: str, instrument_id: str) -> dict[str, bool]:
        if not INSTRUMENT_RE.match(instrument_id):
            raise HTTPException(404, "Introuvable.")
        with ctx.db.transaction() as conn:
            material_or_404(conn, material_id)
            cur = conn.execute("UPDATE instrument_links SET validated = 1 WHERE material_id = ? AND instrument_id = ?",
                               (material_id, instrument_id))
            if cur.rowcount == 0:
                raise HTTPException(404, "Série introuvable.")
        return {"ok": True}

    @router.get("/budget")
    def budget_status() -> dict[str, Any]:
        mode = watch_mode(ctx.budget)
        with ctx.db.connect() as conn:
            serious = serious_event(conn)
        return {"mode": mode.mode, "spent_usd": mode.spent, "cap_usd": mode.cap,
                "reconstruction_spent_usd": round(ctx.budget.spent("reconstruction"), 4),
                "reconstruction_cap_usd": ctx.budget.cap("reconstruction"), "serious_event": serious,
                "raise_headroom_usd": raise_headroom(ctx.budget) if serious else 0.0,
                "freshness": freshness(ctx.db, now())}  # for the top bar, next to the month's AI spend

    @router.post("/budget/raise")
    def budget_raise(body: RaiseBody) -> dict[str, float]:
        with ctx.db.connect() as conn:
            serious = serious_event(conn)
        if not serious:
            raise HTTPException(409, "Le plafond ne se relève que pendant un événement grave en cours.")
        try:
            return {"cap_usd": ctx.budget.raise_watch_cap(body.extra_usd)}
        except BudgetExceeded as exc:
            raise HTTPException(409, str(exc)) from None

    @router.put("/settings/alerts-discreet")
    def alerts_discreet(body: ToggleBody) -> dict[str, bool]:
        with ctx.db.transaction() as conn:
            set_setting(conn, "alerts_discreet", "1" if body.enabled else "0")
        return {"enabled": body.enabled}

    @router.put("/settings/heartbeat")
    def heartbeat_toggle(body: ToggleBody) -> dict[str, bool]:
        if body.enabled and not get_secret("healthcheck"):
            raise HTTPException(409, "Adresse de l'alerte de vie absente : « ./bin/goulot setup ».")
        with ctx.db.transaction() as conn:
            set_setting(conn, "heartbeat_enabled", "1" if body.enabled else "0")
        return {"enabled": body.enabled}

    @router.post("/alerts/test")
    def alerts_test() -> dict[str, Any]:
        from goulot.pipeline.cycle import sender

        send = sender(ctx)
        if send is None:
            raise HTTPException(409, "Aucun canal d'alerte configuré : « ./bin/goulot setup ».")
        try:
            send("Goulot : message de test. Le canal d'alerte fonctionne.")
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__}
        return {"ok": True}

    @router.get("/alerts")
    def alerts_list() -> list[dict[str, Any]]:
        with ctx.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT kind, text, created_at, sent_at, error FROM alerts ORDER BY id DESC LIMIT 50")]

    @router.get("/reliability")
    def reliability(material_id: str | None = None) -> dict[str, Any]:
        today = now().date()
        with ctx.db.connect() as conn:
            if material_id is not None:
                material_or_404(conn, material_id)
            check = chain.verify(conn)
            stats = outcomes.indicators(conn, today, material_id)
            # A deleted material keeps its advices in the ledger (CLAUDE.md, rule 12): shown as such.
            advices = report.rows(conn, material_id, lambda m: prices.best_series(conn, m))
            names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM materials")}
            tabs = []
            for (m,) in conn.execute("SELECT DISTINCT material_id FROM ledger WHERE material_id IS NOT NULL "
                                     "ORDER BY material_id"):
                tabs.append({"id": m, "name": names.get(m, "matière supprimée"), "deleted": m not in names})
            series = _series_payload(prices.best_series(conn, material_id), 12) if material_id else None
            calib = report.calibration(conn, material_id)
        tabs.sort(key=lambda t: (t["deleted"], t["name"].casefold()))
        return {
            "ledger": {"ok": check.ok, "entries": check.entries, "head": check.head[:16], "problem": check.problem,
                       "at_seq": check.at_seq},
            "indicators": stats, "advices": advices[-300:], "series": series, "materials": tabs,
            "calibration": calib, "version_changes": report.version_changes(advices),
            "today": date.isoformat(today),
        }

    @router.get("/reliability/advice/{seq}")
    def advice_dossier(seq: int) -> dict[str, Any]:
        """What Goulot knew the day of a market advice: its events and the sources read by then."""
        with ctx.db.connect() as conn:
            entry = next((e for e in chain.entries(conn, kinds=report.ADVICE_KINDS) if e["seq"] == seq), None)
            if entry is None:
                raise HTTPException(status_code=404, detail="conseil introuvable")
            return {"seq": seq, "knew": report.knew(conn, entry), "inputs_digest": bool(entry.get("inputs_digest"))}

    @router.get("/reliability/advice/{seq}/replay")
    def advice_replay(seq: int) -> dict[str, Any]:
        with ctx.db.connect() as conn:
            try:
                return replay.replay(conn, seq)
            except replay.ReplayError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/reliability/export.csv")
    def reliability_export(material_id: str | None = None) -> Response:
        """Public history: market advices only, never the « Ma matière » column."""
        with ctx.db.connect() as conn:
            if material_id is not None:
                material_or_404(conn, material_id)
            advices = report.rows(conn, material_id, lambda m: prices.best_series(conn, m))
        return Response(report.export_csv(advices), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="goulot-registre.csv"'})

    return router
