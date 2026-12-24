import { Background, Controls, MarkerType, ReactFlow, type Edge, type Node, Panel } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError } from "../api";
import { ChainMap, type MapData, type MineSite } from "../map/ChainMap";
import { MyChainSide, overlay, useMyChain } from "../private/MyChainSide";
import { Locked, usePrivacy } from "../private/privacy";
import { ChainEdge, HoverLabels } from "./ChainEdge";
import { emphasize, hoverStep, loadHoverEffect, saveHoverEffect, type Hover } from "./hover";
import { HEADER_Y, layout } from "./layout";
import { SourceLinks } from "./SourceLinks";
import { approximate, BASIS, clip, CONFIDENCE, COORD_SOURCE, MODE, NODE_TYPE, shareText, STATUS, weeks, type Chain, type ChainNode, type ShareBasis, type SiteStatus } from "./types";
import { UpdatePanel } from "./UpdatePanel";

type Draft = {
  name: string;
  country_iso2: string;
  place: string;
  global_share_pct: string;
  share_basis: ShareBasis;
  share_year: string;
  status: SiteStatus;
  buffer_days: string;
  confidence: "high" | "medium" | "low";
  notes: string;
  city: string;
  position: { lat: number; lon: number; label: string } | null | "reset";
};

// Short basis next to a share in the graph; the full wording is in the node panel.
const SHORT_BASIS: Record<ShareBasis, string> = { production: " prod.", capacity: " capa.", exports: " export.", unknown: "" };
const PRODUCING = new Set(["mine", "plant", "recycler", "company"]);

// Every plain edge, Ma chaîne included, uses the chain edge: when lit, its label is drawn by HoverLabels.
const EDGE_TYPES = { default: ChainEdge };

type City = { name: string; country_iso2: string; lat: number; lon: number };

/** Offline city list (GeoNames): the query never leaves the Mac. */
function PlacePicker(props: { country: string; onPick: (c: City) => void }) {
  const [q, setQ] = useState("");
  const [results, setResults] = useState<City[]>([]);
  useEffect(() => {
    const query = q.trim();
    if (query.length < 2) {
      setResults([]);
      return;
    }
    const id = window.setTimeout(() => {
      const country = /^[A-Z]{2}$/.test(props.country) ? `&country=${props.country}` : "";
      api.get<{ results: City[] }>(`/api/places/cities?q=${encodeURIComponent(query)}${country}`).then(
        (r) => setResults(r.results),
        () => setResults([]),
      );
    }, 250);
    return () => window.clearTimeout(id);
  }, [q, props.country]);
  return (
    <>
      <input value={q} maxLength={60} onChange={(e) => setQ(e.target.value)} aria-label="Ville où placer le maillon" />
      {results.length > 0 && (
        <ul className="plain suggestions">
          {results.map((c) => (
            <li key={`${c.name}-${c.lat}-${c.lon}`}>
              <button
                type="button"
                onClick={() => {
                  props.onPick(c);
                  setResults([]);
                  setQ(c.name);
                }}
              >
                {c.name} ({c.country_iso2})
              </button>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function toDraft(n: ChainNode): Draft {
  return {
    name: n.name,
    country_iso2: n.country_iso2,
    place: n.place,
    global_share_pct: n.global_share_pct === null ? "" : String(n.global_share_pct),
    share_basis: n.share_basis,
    share_year: n.share_year === null ? "" : String(n.share_year),
    status: n.status,
    buffer_days: n.buffer_days === null ? "" : String(n.buffer_days),
    confidence: n.confidence,
    notes: n.notes,
    city: "",
    position: null,
  };
}

export function ChainView(props: { materialId: string; onBack: () => void }) {
  const [chain, setChain] = useState<Chain | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [ack, setAck] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [mode, setMode] = useState<"type" | "mine">("type");
  const [view, setView] = useState<"graph" | "map">("graph");
  const [map, setMap] = useState<MapData | null>(null);
  const [hover, setHover] = useState<Hover>(null);
  const [hoverOn, setHoverOn] = useState<boolean>(loadHoverEffect);
  const pointAt = (h: Hover) => setHover(hoverOn ? h : null);
  const [zoomStep, setZoomStep] = useState<1 | 2 | 3 | 4>(1);
  const { vaultOpen, presenting } = usePrivacy();
  const my = useMyChain(props.materialId);

  const load = useCallback(async () => {
    try {
      setChain(await api.get<Chain>(`/api/materials/${props.materialId}/chain`));
      setMap(await api.get<MapData>(`/api/materials/${props.materialId}/map`));
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Erreur.");
    }
  }, [props.materialId]);

  useEffect(() => {
    void load();
  }, [load]);

  const sources = useMemo(() => new Map((chain?.sources ?? []).map((s) => [s.ref, s])), [chain]);

  const flow = useMemo(() => {
    if (!chain) return { nodes: [] as Node[], edges: [] as Edge[] };
    const { positions: pos, headers } = layout(chain.nodes);
    const titles: Node[] = headers.map((h) => ({
      id: `col:${h.label}`,
      position: { x: h.x, y: HEADER_Y },
      data: { label: h.label },
      className: "col-header",
      draggable: false,
      selectable: false,
      connectable: false,
      focusable: false,
    }));
    const nodes: Node[] = [...titles, ...chain.nodes.map((n) => ({
      id: n.node_key,
      position: pos.get(n.node_key) ?? { x: 0, y: 0 },
      data: {
        label: (
          <div>
            <div className="node-name">{clip(n.name, 60)}</div>
            <div className="node-sub">
              {NODE_TYPE[n.node_type] ?? n.node_type}
              {n.country_iso2 !== "unknown" ? ` · ${n.country_iso2}` : ""}
              {n.global_share_pct !== null ? ` · ${n.global_share_pct} %${SHORT_BASIS[n.share_basis]}` : ""}
            </div>
            {(n.status === "closed" || n.status === "idled" || n.status === "project") && <div className="node-flag">{STATUS[n.status]}</div>}
            {n.confidence === "low" && <div className="node-flag">confiance faible</div>}
          </div>
        ),
      },
      className: `chain-node conf-${n.confidence}${n.tier === 0 ? " purchased" : ""}${n.status === "closed" || n.status === "project" ? " inactive" : ""}${selected === n.node_key ? " selected" : ""}`,
      sourcePosition: "right" as Node["sourcePosition"],
      targetPosition: "left" as Node["targetPosition"],
      draggable: false,
    }))];
    const edges: Edge[] = chain.edges.map((e) => ({
      id: String(e.id),
      source: e.from_key,
      target: e.to_key,
      label: e.transport_mode !== "none" && e.lead_time_days ? `${MODE[e.transport_mode]} · ${weeks(e.lead_time_days)}` : undefined,
      className: `chain-edge conf-${e.confidence}`,
      markerEnd: { type: MarkerType.ArrowClosed },
    }));
    return mode === "mine" && vaultOpen ? overlay(chain, nodes, edges, my.data, selected, presenting) : { nodes, edges };
  }, [chain, selected, mode, vaultOpen, my.data, presenting]);
  const shown = useMemo(() => emphasize(flow.nodes, flow.edges, hover), [flow, hover]);

  if (!chain) return <section className="panel">{message ?? "Chargement…"}</section>;

  const node = chain.nodes.find((n) => n.node_key === selected) ?? null;
  // Ma chaîne on the map: vault open, « Ma chaîne » chosen, not while presenting.
  const mineSites: MineSite[] | null =
    mode === "mine" && vaultOpen && !presenting && my.data
      ? my.data.chain.sites
          .filter((x) => x.lat !== null && x.lon !== null)
          .map((x) => ({ id: x.id, name: x.name, role: x.role, city: x.city, country_iso2: x.country_iso2, lat: x.lat!, lon: x.lon!, node_key: x.node_key }))
      : null;
  const lowCount = chain.nodes.filter((n) => n.confidence === "low").length;
  const editable = chain.material.status === "review" || chain.material.status === "validated";

  const save = async () => {
    if (!node || !draft) return;
    const num = (v: string) => (v.trim() === "" ? null : Number(v.replace(",", ".")));
    try {
      await api.patch(`/api/materials/${props.materialId}/nodes/${node.node_key}`, {
        name: draft.name,
        country_iso2: draft.country_iso2.trim().toUpperCase() || "unknown",
        place: draft.place,
        global_share_pct: num(draft.global_share_pct),
        ...(num(draft.global_share_pct) === null
          ? {}
          : { share_basis: draft.share_basis, share_year: draft.share_year.trim() === "" ? null : Math.round(Number(draft.share_year)) }),
        ...(PRODUCING.has(node.node_type) ? { status: draft.status } : {}),
        buffer_days: num(draft.buffer_days),
        confidence: draft.confidence,
        notes: draft.notes,
        ...(draft.position === "reset"
          ? { lat: null, lon: null }
          : draft.position
            ? { lat: draft.position.lat, lon: draft.position.lon }
            : {}),
      });
      setDraft(null);
      setMessage("Maillon corrigé.");
      await load();
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Erreur.");
    }
  };

  const validate = async () => {
    try {
      await api.post(`/api/materials/${props.materialId}/validate`, { acknowledge_injection: ack });
      setMessage("Chaîne validée. La veille sur cette chaîne arrive en phase 3.");
      await load();
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Erreur.");
    }
  };

  return (
    <div className="chain-page">
      <header className="chain-head">
        <button className="tab" onClick={props.onBack}>
          ← Marchés
        </button>
        <h2>Chaîne d'approvisionnement : {chain.material.name}</h2>
        <span className="muted mono">CAS {chain.material.cas}</span>
        <span className="muted">
          · {chain.nodes.length} maillons · {lowCount} en confiance faible ·{" "}
          {chain.material.status === "validated" ? "validée" : "à relire"}
          {chain.update.freshness.age_days !== null ? ` · chaîne de ${chain.update.freshness.age_days} j` : ""}
        </span>
        {chain.update.freshness.pending > 0 && (
          <button className="badge pot" onClick={() => setSelected(null)}>
            {chain.update.freshness.pending} proposition{chain.update.freshness.pending > 1 ? "s" : ""} à relire
          </button>
        )}
        {chain.update.freshness.pending === 0 && chain.update.freshness.advised && <span className="badge pot">mise à jour conseillée</span>}
      </header>
      <div className="row">
        <div className="segmented" role="group" aria-label="Vue de la chaîne">
          <button className={mode === "type" ? "tab active" : "tab"} onClick={() => setMode("type")}>
            Chaîne type
          </button>
          <button className={mode === "mine" ? "tab active" : "tab"} onClick={() => setMode("mine")}>
            Ma chaîne
          </button>
        </div>
        <div className="segmented" role="group" aria-label="Présentation">
          <button className={view === "graph" ? "tab active" : "tab"} aria-pressed={view === "graph"} onClick={() => setView("graph")}>
            Graphe
          </button>
          <button className={view === "map" ? "tab active" : "tab"} aria-pressed={view === "map"} onClick={() => setView("map")}>
            Carte
          </button>
        </div>
        {view === "graph" && (
          <div className="segmented" role="group" aria-label="Effet au survol" title="Agrandit le maillon ou le lien sous la souris et estompe le reste">
            <span className="segmented-label">Effet au survol</span>
            {[true, false].map((on) => (
              <button
                key={String(on)}
                className={hoverOn === on ? "tab active" : "tab"}
                aria-pressed={hoverOn === on}
                onClick={() => {
                  setHoverOn(on);
                  saveHoverEffect(on);
                  setHover(null);
                }}
              >
                {on ? "Activé" : "Désactivé"}
              </button>
            ))}
          </div>
        )}
        {mode === "mine" && vaultOpen && view === "graph" && (
          <span className="legend">
            <span className="swatch mine" /> Ma chaîne (épaisseur = part) <span className="swatch private" /> Site privé{" "}
            <span className="swatch faded" /> Pas chez toi
          </span>
        )}
      </div>
      {message && <p className="banner">{message}</p>}
      {mode === "mine" && my.message && <p className="banner">{my.message}</p>}
      {chain.injection_suspected && (
        <p className="banner">
          Une page lue pendant la recherche contenait des consignes adressées à l'IA. Relis les sources avant de valider.
        </p>
      )}
      <div className="chain-layout">
        {view === "map" ? (
          <div className="chain-map-view">
            {map ? (
              <ChainMap
                data={map}
                mine={mineSites}
                onShowInGraph={(key) => {
                  setView("graph");
                  setSelected(key);
                  setDraft(null);
                }}
              />
            ) : (
              <p className="muted">Carte en cours de chargement…</p>
            )}
          </div>
        ) : (
        <div className={`chain-graph hz-${zoomStep}`}>
          <ReactFlow
            nodes={shown.nodes}
            edges={shown.edges}
            edgeTypes={EDGE_TYPES}
            onNodeMouseEnter={(_, n) => pointAt(n.id.startsWith("col:") ? null : { kind: "node", id: n.id })}
            onNodeMouseLeave={() => setHover(null)}
            onEdgeMouseEnter={(_, e) => pointAt({ kind: "edge", id: e.id })}
            onEdgeMouseLeave={() => setHover(null)}
            onPaneClick={() => setHover(null)}
            onInit={(rf) => setZoomStep(hoverStep(rf.getZoom()))}
            onMoveEnd={(_, vp) => setZoomStep(hoverStep(vp.zoom))}
            onNodeClick={(_, n) => {
              if (n.id.startsWith("col:")) return;
              setSelected(n.id);
              setDraft(null);
            }}
            nodesConnectable={false}
            zoomOnScroll={false}
            preventScrolling={false}
            fitView
            colorMode="dark"
          >
            <Background />
            <Controls showInteractive={false} />
            <Panel position="top-right" className="graph-hint">Zoom : boutons + et −, ou pincer le pavé tactile</Panel>
            <HoverLabels edges={shown.edges} step={zoomStep} />
          </ReactFlow>
        </div>
        )}
        <aside className="panel side">
          {mode === "mine" ? (
            vaultOpen ? (
              chain.material.status === "validated" ? (
                <MyChainSide materialId={props.materialId} chain={chain} selected={selected} my={my} onSelect={setSelected} />
              ) : (
                <p className="muted">Valide d'abord la chaîne type : Ma chaîne se pose dessus.</p>
              )
            ) : (
              <Locked />
            )
          ) : node ? (
            <>
              <p className="eyebrow">Maillon sélectionné</p>
              <h3 className="title">{clip(node.name, 120)}</h3>
              <dl className="facts">
                <dt>Rôle</dt>
                <dd>
                  {NODE_TYPE[node.node_type] ?? node.node_type} · {clip(node.product, 120)}
                </dd>
                <dt>Lieu</dt>
                <dd>
                  {node.place !== "unknown" ? clip(node.place, 120) : "non précisé"}
                  {node.country_iso2 !== "unknown" ? ` (${node.country_iso2})` : ""}
                </dd>
                {PRODUCING.has(node.node_type) && (
                  <>
                    <dt>État</dt>
                    <dd className={node.status === "closed" || node.status === "idled" ? "warn" : undefined}>{STATUS[node.status]}</dd>
                  </>
                )}
                {node.registry && (
                  <>
                    <dt>Registre officiel</dt>
                    <dd className={node.registry.status === "bound" ? undefined : "muted"}>{clip(node.registry.text, 320)}</dd>
                  </>
                )}
                {node.weather && (
                  <>
                    <dt>Météo</dt>
                    <dd className={node.weather.covered ? undefined : "muted"}>{clip(node.weather.text, 200)}</dd>
                  </>
                )}
                <dt>Position</dt>
                <dd className={approximate(node) ? "muted" : undefined}>
                  {COORD_SOURCE[node.coord_source]}
                  {node.added_by === "goulot" ? " · route probable, ajoutée par Goulot" : ""}
                </dd>
                {node.global_share_pct !== null && (
                  <>
                    <dt>Part mondiale</dt>
                    <dd className={node.share_basis === "unknown" ? "muted" : undefined}>{shareText(node)}</dd>
                  </>
                )}
                {node.capacity_text !== "unknown" && (
                  <>
                    <dt>Capacité</dt>
                    <dd>{clip(node.capacity_text, 120)}</dd>
                  </>
                )}
                <dt>Stock tampon</dt>
                <dd>
                  {node.buffer_days !== null ? weeks(node.buffer_days) : "—"}
                  {node.buffer_is_default ? " (valeur par défaut, hypothèse)" : ""}
                </dd>
                <dt>Délai jusqu'à toi</dt>
                <dd>
                  {node.delay
                    ? node.delay.low === node.delay.high
                      ? weeks(node.delay.days)
                      : `${weeks(node.delay.low)} à ${weeks(node.delay.high)}`
                    : "aucun chemin jusqu'à la matière"}
                </dd>
                <dt>Confiance</dt>
                <dd>
                  {CONFIDENCE[node.confidence]}
                  {node.user_modified ? " · corrigé par toi" : ""}
                </dd>
                {node.notes && (
                  <>
                    <dt>Notes</dt>
                    <dd>{clip(node.notes)}</dd>
                  </>
                )}
              </dl>
              {node.anomalies.length > 0 && (
                <ul className="plain warn">
                  {node.anomalies.map((a) => (
                    <li key={a}>{clip(a)}</li>
                  ))}
                </ul>
              )}
              <p className="eyebrow">Sources</p>
              <SourceLinks refs={node.source_refs} sources={sources} />
              {chain.edges
                .filter((e) => e.from_key === node.node_key)
                .map((e) => (
                  <p key={e.id} className="muted">
                    Vers {chain.nodes.find((n) => n.node_key === e.to_key)?.name ?? e.to_key} : {MODE[e.transport_mode]}
                    {e.lead_time_days !== null ? `, ${weeks(e.lead_time_days)} (${BASIS[e.lead_time_basis]})` : ""}
                  </p>
                ))}
              {editable && !draft && <button onClick={() => setDraft(toDraft(node))}>Corriger ce maillon</button>}
              {draft && (
                <div className="form">
                  <label>
                    Nom
                    <input value={draft.name} maxLength={200} onChange={(e) => setDraft({ ...draft, name: e.target.value })} />
                  </label>
                  <label>
                    Pays (code ISO à 2 lettres)
                    <input value={draft.country_iso2} maxLength={7} onChange={(e) => setDraft({ ...draft, country_iso2: e.target.value })} />
                  </label>
                  <label>
                    Lieu
                    <input value={draft.place} maxLength={200} onChange={(e) => setDraft({ ...draft, place: e.target.value })} />
                  </label>
                  <label>
                    Placer sur une ville
                    <PlacePicker
                      country={draft.country_iso2.trim().toUpperCase()}
                      onPick={(c) => setDraft({ ...draft, position: { lat: c.lat, lon: c.lon, label: c.name } })}
                    />
                  </label>
                  <p className="muted small">
                    {draft.position === "reset"
                      ? "Position recalculée par Goulot à l'enregistrement."
                      : draft.position
                        ? `Nouvelle position : ${draft.position.label}.`
                        : `Position actuelle : ${COORD_SOURCE[node.coord_source]}.`}{" "}
                    {node.coord_source === "user" && draft.position !== "reset" && (
                      <button type="button" onClick={() => setDraft({ ...draft, position: "reset" })}>
                        Rendre la position à Goulot
                      </button>
                    )}
                  </p>
                  <label>
                    Part mondiale, en %
                    <input value={draft.global_share_pct} inputMode="decimal" onChange={(e) => setDraft({ ...draft, global_share_pct: e.target.value })} />
                  </label>
                  {draft.global_share_pct.trim() !== "" && (
                    <>
                      <label>
                        Cette part est une part…
                        <select value={draft.share_basis} onChange={(e) => setDraft({ ...draft, share_basis: e.target.value as ShareBasis })}>
                          <option value="production">de la production mondiale</option>
                          <option value="capacity">de la capacité mondiale</option>
                          <option value="exports">des exportations mondiales</option>
                          <option value="unknown">je ne sais pas</option>
                        </select>
                      </label>
                      <label>
                        Année du chiffre
                        <input value={draft.share_year} inputMode="numeric" maxLength={4} onChange={(e) => setDraft({ ...draft, share_year: e.target.value })} />
                      </label>
                    </>
                  )}
                  {PRODUCING.has(node.node_type) && (
                    <label>
                      État du site
                      <select value={draft.status} onChange={(e) => setDraft({ ...draft, status: e.target.value as SiteStatus })}>
                        <option value="operating">en service</option>
                        <option value="idled">à l'arrêt</option>
                        <option value="closed">fermé (plus surveillé)</option>
                        <option value="project">en projet (pas encore surveillé)</option>
                        <option value="unknown">non précisé</option>
                      </select>
                    </label>
                  )}
                  <label>
                    Stock tampon, en jours
                    <input value={draft.buffer_days} inputMode="decimal" onChange={(e) => setDraft({ ...draft, buffer_days: e.target.value })} />
                  </label>
                  <label>
                    Confiance
                    <select value={draft.confidence} onChange={(e) => setDraft({ ...draft, confidence: e.target.value as Draft["confidence"] })}>
                      <option value="high">Élevée</option>
                      <option value="medium">Moyenne</option>
                      <option value="low">Faible</option>
                    </select>
                  </label>
                  <label>
                    Notes
                    <input value={draft.notes} maxLength={1000} onChange={(e) => setDraft({ ...draft, notes: e.target.value })} />
                  </label>
                  <div className="row">
                    <button className="primary" onClick={save}>
                      Enregistrer
                    </button>
                    <button onClick={() => setDraft(null)}>Annuler</button>
                  </div>
                </div>
              )}
            </>
          ) : (
            <>
              <p className="eyebrow">Relecture</p>
              <p>Clique sur un maillon pour voir son rôle, ses sources et son délai jusqu'à toi.</p>
              <UpdatePanel materialId={props.materialId} chain={chain} sources={sources} editable={editable} onChanged={load} />
              {chain.routes.length > 0 && (
                <>
                  <p className="eyebrow">Voies de production</p>
                  <ul className="plain">
                    {chain.routes.map((r) => (
                      <li key={r.route_key}>
                        {clip(r.name, 160)}
                        {r.global_share_pct !== null ? ` · ${r.global_share_pct} %` : ""}
                      </li>
                    ))}
                  </ul>
                </>
              )}
              {chain.risks.length > 0 && (
                <>
                  <p className="eyebrow">Risques structurels</p>
                  <ul className="plain">
                    {chain.risks.map((r, i) => (
                      <li key={i}>{clip(r.description)}</li>
                    ))}
                  </ul>
                </>
              )}
              {chain.dates.length > 0 && (
                <>
                  <p className="eyebrow">Échéances connues</p>
                  <ul className="plain">
                    {chain.dates.map((d, i) => (
                      <li key={i} className={d.date.slice(0, 7) < new Date().toISOString().slice(0, 7) ? "muted" : undefined}>
                        <span className="mono">{d.date}</span> {clip(d.what, 200)}
                        {d.date.slice(0, 7) < new Date().toISOString().slice(0, 7) ? " (échue)" : ""}
                      </li>
                    ))}
                  </ul>
                </>
              )}
              {chain.open_questions.length > 0 && (
                <>
                  <p className="eyebrow">Questions ouvertes</p>
                  <ul className="plain muted">
                    {chain.open_questions.map((q, i) => (
                      <li key={i}>{clip(q)}</li>
                    ))}
                  </ul>
                </>
              )}
              {chain.material.hs_codes.some((h) => h.verified) && (
                <p className="muted">
                  Codes douaniers (ECICS, inventaire douanier européen) :{" "}
                  {chain.material.hs_codes.filter((h) => h.verified).map((h) => h.cn8 ?? h.code).join(", ")}.
                </p>
              )}
              {chain.material.hs_codes.some((h) => !h.verified) && (
                <p className="muted">
                  Codes douaniers proposés par la reconstruction :{" "}
                  {chain.material.hs_codes.filter((h) => !h.verified).map((h) => h.code).join(", ")} (à vérifier).
                </p>
              )}
              {chain.material.status === "review" && (
                <div className="validate">
                  {chain.injection_suspected && (
                    <label className="row">
                      <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
                      J'ai relu les sources signalées
                    </label>
                  )}
                  <button className="primary" disabled={chain.injection_suspected && !ack} onClick={validate}>
                    Valider la chaîne
                  </button>
                  <p className="muted">Rien n'est surveillé avant la validation.</p>
                </div>
              )}
            </>
          )}
        </aside>
      </div>
    </div>
  );
}
